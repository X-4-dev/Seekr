# IP Rotator

15 egress addresses for Seekr: 12 managed WireGuard lanes, 2 permanent
operator-owned VPS lanes, and the host's own IP, load-balanced by HAProxy at
`100.64.10.14:3128`.

## Layout

Lane *N* is permanently `vpnN` -> `wireguard/wgN.conf` -> HAProxy server `vpnN`.
Only the `Endpoint` inside the conf ever changes; that is what makes automatic
swapping cheap.

| Service | Role |
| --- | --- |
| `haproxy` | `:3128` frontend, `leastconn` across all 15 exits |
| `vpn1..vpn12` | WireGuard + tinyproxy lanes, endpoints chosen by the manager |
| `la1`, `la2` | **static lanes** — permanent operator-owned VPS exits, never swapped |
| `host-exit` | tinyproxy with no tunnel — the host-IP exit |
| `vpn-probe` | the 13th VPN connection, reserved for probing, **never** in the backend |
| `rotator-init` | one-shot: guarantees every lane conf exists before lanes start |
| `rotator-manager` | monitors, ranks, and swaps endpoints |

Host-side tools, all run against `state/` and none of them touching the stack:

| Tool | Answers |
| --- | --- |
| `census.py` | how reliable is each endpoint, and is the pool bigger than `lane_count`? |
| `diff_snapshots.py` | what happened between two snapshots — the window, not the lifetime |
| `snapshot-state.sh` | cron job that takes those snapshots |
| `IP-Tester.py` | an independent exit check that does not trust the manager's bookkeeping |

Design and implementation notes — **both are historical**, superseded as a
statement of current behaviour by this README and the hand-offs; read them for
the reasoning, not the shape of the code:

- `docs/superpowers/specs/2026-08-29-ip-rotator-endpoint-manager-design.md`
- `docs/superpowers/plans/2026-08-29-ip-rotator-endpoint-manager.md` — **done,
  do not implement it**

Current state and how to review a run:

- `docs/superpowers/handoffs/2026-08-29-ip-rotator-census-handoff.md` (§0.1 the
  census result)
- `docs/superpowers/handoffs/2026-08-30-ip-rotator-logging-review-handoff.md`

## Secrets

`vpn-confs/` (the `wg0.conf` key template and `endpoints.txt`), `vps-confs/`
(the static lanes' own configs) and `wireguard/` (the generated lane confs) are
gitignored and exist **only on the deployment host**. `wg0.conf` is the single
hand-maintained source of key material for the lanes: the manager copies every
line of it verbatim except `Endpoint`, so rotating keys is still a one-file
edit. The `vps-confs/` files are separate key material entirely — their own
keypairs and tunnel addresses — which is why those exits cannot be lanes.

## Deploying

**Status: this stack has never been started on the Debian production host.**
Everything below is assembled from the code, the compose file and the two live
runs on the Windows dev box (2026-08-29 drive, 2026-08-29/30 nine-hour soak).
Where a step has been measured it says so; where it has only been reasoned from
the source it says that too. The first production run is still a first run.

### What the host must provide

| Requirement | Why | Check |
| --- | --- | --- |
| Docker Engine + Compose v2 | the whole stack is one compose project | `docker compose version` |
| A kernel that can bring up WireGuard | each lane runs `wg-quick` *inside* its container with `NET_ADMIN` + `SYS_MODULE`; there is no userspace fallback | `sudo modprobe wireguard && echo ok` |
| Outbound UDP 51820 to `*.vpn-provider.example` | tunnel transport for all 15 connections | a lane that never handshakes looks exactly like a dead endpoint |
| The bind address present on an interface | `haproxy` binds `:3128` and the manager `:9101` to `${ROTATOR_BIND_IP:-100.64.10.14}` — the production tailnet address, **not** `0.0.0.0` | `ip -4 addr show \| grep 100.64.10.14`; if it is absent both containers fail to start |
| Registry access to `registry.example` | **nothing is built on the deployment host** — both images are pulled | `docker pull registry.example/ip-rotator-manager:latest` |
| ~150 MB of disk for telemetry | 100 MB of pinned manager log + ~3 MB of snapshots at 30 days | see the retention table under *Reviewing a production run* |

Two things worth being explicit about before this goes on a production box:

- **The bind address is the entire access control.** Neither `:3128` nor
  `:9101` authenticates: `:3128` is an open forward proxy and `:9101` exposes
  lane state. They are safe only because they are bound to a tailnet address.
  Never move either to `0.0.0.0`.
- **The manager mounts `/var/run/docker.sock`**, which is root-equivalent on the
  host. It needs it to restart lane containers; there is no lesser privilege
  that does the job.

On production no `ROTATOR_BIND_IP` is needed — the compose default *is* the
production address. Every other host must set it (there is no `.env`), and the
dev box uses `ROTATOR_BIND_IP=127.0.0.1`.

### The two images

| Image | Where it comes from |
| --- | --- |
| `registry.example/ip-rotator-manager:latest` | built and pushed by `./build_manager.sh` from `./manager`. `rotator-init` runs the **same** image with `--bootstrap`, so the two can never drift. |
| `registry.example/proxy-vpn:latest` | WireGuard + tinyproxy; used by all 12 lanes, the static lanes `la1`/`la2`, `host-exit` and `vpn-probe`. **It is not built from this repo.** It predates this work and changing it is an explicit non-goal of the design. |

The `proxy-vpn` note is a real gap, not an omission from this guide: the header
comment in `docker-compose.yaml` still says the image is built "from the
Dockerfile in this directory", and there is no such Dockerfile here. Treat the
image as an external dependency — whatever produced it lives outside this tree,
and a deployment host that cannot pull it has no way to rebuild it from source.

**Verify the manager image against the checkout before deploying.** It is built
elsewhere, so its freshness cannot be inferred from a local build — and this is
not hypothetical: on 2026-08-30 the published image was at `b3adf33` and missing
`68e3b05`, the guard that stops a logging failure aborting a swap.

```bash
docker pull registry.example/ip-rotator-manager:latest
docker run --rm --entrypoint sh registry.example/ip-rotator-manager:latest -c \
  'cd /app/manager && for f in *.py config.yaml; do
     printf "%s %s\n" "$(tr -d "\r" < $f | md5sum | cut -d" " -f1)" "$f"; done | sort -k2'
(cd manager && for f in *.py config.yaml; do
   printf "%s %s\n" "$(tr -d '\r' < $f | md5sum | cut -d' ' -f1)" "$f"; done | sort -k2)
```

The two listings must match. **Strip CR before hashing** — a checkout made with
`core.autocrlf=true` holds CRLF while the image holds LF, and a plain `md5sum`
then reports *every file* as different. A real mismatch names one or two
files; CRLF names every one of them. If they differ, run `./build_manager.sh`
(from a machine with registry push rights) before going any further.

### Files that must exist before the first start

`vpn-confs/`, `vps-confs/`, `wireguard/` and `state/` are all gitignored, so
**a fresh checkout has none of them** and `rotator-init` fails immediately.

| Path | Provided by | If it is missing |
| --- | --- | --- |
| `vpn-confs/wg0.conf` | you, by hand — the single source of key material | `rotator-init` cannot render any lane conf |
| `vps-confs/la1.conf`, `la2.conf` | you, by hand — the static lanes' own key material, never rewritten | compose binds each as a *file*: absent, Docker creates a **directory** and the exit silently egresses as the host |
| `vpn-confs/endpoints.txt` | you, by hand — one hostname per line; blank lines and `#` comments are skipped | bootstrap raises: it needs at least `lane_count` endpoints |
| `state/` | create it; the manager writes `rotator-state.json` into it | Docker creates it root-owned, which is fine for the manager and a problem for the snapshot cron |
| `wireguard/` | **`rotator-init` generates it** — never hand-write `wgN.conf` | compose binds each `wgN.conf` as a *file*: if it is absent Docker creates a **directory** there and the lane fails confusingly |

**Seed `state/rotator-state.json` before the first start.** A cold start is not
merely slower, it is briefly unable to replace a failed lane:

| | `endpoints_known` | `pick_candidate` returns |
| --- | --- | --- |
| cold, before the first verify tick | 0 | **`None`** |
| cold, after it | **exactly `lane_count`** | **`None`** |
| seeded with the census state | 65, of which 43 score above zero | `uk-02` (10/10, 55 ms, score 0.828) |

**`endpoints_known` counts endpoints that have been *probed*, not endpoints
available.** Nothing pre-registers `endpoints.txt`: `state.endpoints` is written
only by `record_probe`, so a cold manager settles on exactly `lane_count` once
the first verify tick has recorded the lanes' own endpoints. A 65-line
`endpoints.txt` and `"endpoints_known": 14` are perfectly consistent, and that
14 is the shape of the failure, not evidence against it — every endpoint it
knows is already bolted to a lane, so there is nothing spare to swap to.

`score()` is `0.0` for any endpoint with no successful probe and `_eligible`
only yields candidates above zero, so until the sweep has probed a benched
endpoint *successfully* a lane that dies logs `no candidate qualifies` and stays
down. At ~117 s per probe with 22 of the 65 endpoints dead, that window is
minutes.

Copying the dev box's accumulated `rotator-state.json` across closes it and
carries 9 hours of census with it. That copy is safe:

- `reconcile_lanes` treats the host's own `wgN.conf` as authoritative, so the
  dev box's lane assignments do not survive the copy.
- Endpoint reliability is a property of the endpoint, not of the client.
- `penalty_until` / `cooloff_until` are absolute epochs from the old run and are
  therefore already expired.
- The 22 never-worked endpoints stay excluded for free by the same score-0 gate
  — you inherit "do not bother with these" at no cost.

**Copy it with the manager STOPPED, or you destroy it.** `State.load` runs
exactly once, in `main()`, at process start; `_save()` runs every tick inside
`run_forever`. Dropping the file in under a live manager therefore seeds
nothing — the running manager never re-reads it, and overwrites it with its own
in-memory state within ~30 s. The census is then gone from the host too, and
`endpoints_known` still reads `lane_count`, which looks exactly like the copy
having had no effect rather than having been undone. Measured on the 2026-08-31
deploy. This is the realistic case, because you only reach for the seed *after*
you have seen `no candidate qualifies` — by which time the stack is up.

```bash
# 1. STOP first. -t 90, not -t 30 (see Stopping). Expect exit 0.
sudo docker stop -t 90 ip_rotator-manager

# 2. Only now copy it in.
scp <devbox>:/path/to/tools/ip-rotator/state/rotator-state.json state/

# 3. Verify on THIS host, before starting. Must print 65.
jq '.endpoints | length' state/rotator-state.json
ls -la state/                    # delete any stale rotator-state.json.tmp

# 4. Start, and confirm the load actually happened.
sudo docker start ip_rotator-manager
curl -s http://<host>:9101/status | jq '{endpoints_known, distinct_exit_ips}'
```

**Cold start also chooses bad endpoints, not just few of them.** `bootstrap`
seeds lane N with `seeds[(lane - 1) % len(seeds)]` — the head of
`endpoints.txt` in file order, with no quality filter whatsoever. The census
found 22 of 65 endpoints dead, so the alphabetical head is roughly a third dead
by construction. The 2026-08-31 deploy came up with **6 of 14 lanes holding no
exit at all** (`at-01`, `bel-01`, `bel-stream`, `br-03`, `br-04`, `ca-mnt2`) and
nothing to replace them with; `wg show` confirmed all 14 tunnels were up, so
this does not look like a tunnel fault. Seeding fixes both halves at once — the
manager gets 43 scored candidates and swaps the dead lanes out within minutes,
instead of waiting out a 50–60 minute sweep pass to discover its first
replacement.

**Never delete this file.** It is a cumulative accumulator spanning every run,
which is also why any figure taken from it must be computed as *live minus
baseline* — the soak's lifetime rate read 88% while its own window ran at 92.2%.

### Getting the tree onto the host: clone, do not copy

The mounted config files must reach the host with **LF** endings. This repo is
developed on Windows with `core.autocrlf=true`, so the working tree holds CRLF
for anything `.gitattributes` does not pin — and `scp`/WinSCP of the working
tree carries those CRLFs to Debian, where a Linux daemon parses them verbatim.

tinyproxy 1.11.2 is the strict parser. A CRLF `tinyproxy.conf` gives every lane:

```
[entrypoint] Starting tinyproxy
ERROR: Syntax error on line 1
Unable to parse config file. Not starting.
ip_rotator-vpnN exited with code 70 (restarting)
```

Note the WireGuard bring-up above it succeeds — `wg-quick` tolerates CRLF and
the lane confs are generated on the host anyway, so the tunnel comes up and
then the proxy dies. The failure looks like a networking problem and is not.

`.gitattributes` now pins `*.conf`, `*.cfg`, `*.yaml` and `*.yml` to `eol=lf`,
so a **fresh `git clone` on the host is always correct**. If you copied the
tree instead, or are on a checkout that predates that rule:

```bash
# Confirm before changing anything -- CR shows as ^M.
grep -lU $'\r' tinyproxy.conf haproxy.cfg docker-compose.yaml manager/config.yaml

sed -i 's/\r$//' tinyproxy.conf
docker compose up -d
```

`tests/test_line_endings.py` fails on any CR in these four files.

### First deploy, step by step

```bash
ROTATOR=/opt/seekr/tools/ip-rotator      # wherever the checkout lives
cd "$ROTATOR"

# 1. Secrets and seed state in place (none of these come from git)
ls vpn-confs/wg0.conf vpn-confs/endpoints.txt state/rotator-state.json

# 2. Both images pullable, manager verified against the tree (above)
docker pull registry.example/ip-rotator-manager:latest
docker pull registry.example/proxy-vpn:latest

# 3. Compose parses on this host
docker compose config >/dev/null

# 4. Generate the lane confs, alone. Exits 0; creates 14 + wg-probe.conf.
docker compose run --rm rotator-init
ls wireguard/                     # wg1..wg14.conf, wg-probe.conf

# 5. Dry run: probes the pool and prints the plan. No lane is touched.
docker compose run --rm rotator-manager --dry-run

# 6. Up
docker compose up -d
date -u '+started %Y-%m-%d %H:%M:%S UTC'    # write it down; rates need it
```

What to expect, from the dev-box drive:

| when | what |
| --- | --- |
| 0–2 min | 18 containers running, tunnels handshake, `reconciled N lane(s)` |
| ≤120 s | **no swaps** — `startup_grace_seconds` suppresses boot noise. A swap inside the first two minutes is a regression, not luck. |
| ~3 min | first verify tick; `distinct_exit_ips` becomes meaningful |
| every ~2 min | one sweep probe |
| hourly | a full sweep pass completes (~50–60 min of probing) |

Two things about step 5 that are easy to misread. `docker compose run` starts
the service's **dependencies**, so on a cold host the dry run brings HAProxy,
the 12 lanes, the two static lanes and the probe up — that is what it needs, not a way to test
without touching the stack. And "changes nothing" means *no lane changes*: the
dry run sweeps, so it does re-point `wg-probe.conf` and restart the probe
container. `wireguard/wg1..wg12.conf` mtimes must be unchanged afterwards, and
`git status` must be clean.

18 running containers is `12 lanes + la1 + la2 + host-exit + vpn-probe + haproxy + manager`.
`rotator-init` is a one-shot and has already exited, so it shows up under
`docker ps -a` as `Exited (0)`, never under a plain `docker ps`.

### Verifying the deploy

```bash
docker ps --filter name=ip_rotator --format '{{.Names}} {{.Status}}'
docker logs ip_rotator-manager 2>&1 | grep -cE "tick failed|Traceback"   # expect 0
curl -s http://100.64.10.14:9101/status | jq '{lane_count, distinct_exit_ips, endpoints_known}'
python3 IP-Tester.py            # needs `requests`; run it ON the rotator host
```

`distinct_exit_ips` should equal `lane_count` (14/14). It counts **lanes only** —
`host-exit` is the 15th exit and never appears in it.

**Check `endpoints_known` on that first poll: it must read 65, not 14.** It is
the only field that proves the seed was actually loaded. `distinct_exit_ips`
looks healthy either way, and `lane_count` is read from the config rather than
measured, so neither of them can tell you. `endpoints_known == lane_count` means
the manager is running cold and cannot replace a single failed lane — go back to
*Seed `state/rotator-state.json`* and re-do the copy with the manager stopped.

Two lanes (`auau`, `au-stream`) are rotating-residential and return a different
address per request, so `distinct_exit_ips` wobbles by a lane or two and a
sampling tester will report *more* unique IPs than you have lanes. Unique IPs
observed by a tester is not a count of working exits — use `distinct_exit_ips`
and the per-lane check below, not the tester, to answer "how many exits do I
have".

```bash
# Ground truth per lane; colliding or dead lanes sort together.
for c in $(sudo docker ps --format '{{.Names}}' | grep -E 'ip_rotator-(vpn[0-9]+|host-exit)$'); do
  printf '%-24s %s\n' "$c" "$(sudo docker exec "$c" curl -s --max-time 20 https://api.ipify.org || echo FAIL)"
done | sort -k2
```

**`IP-Tester.py` will flag roughly 1 request in 15 as `⚠️ LEAK`, and that is
correct behaviour.** It compares each request's exit against the IP of whatever
machine it runs on, and `host-exit` egresses as the rotator host by design — operator-confirmed: it is one
more exit address, and the most reliable one. A *real* leak is a lane egressing
as the host, which is what the manager's own leak check catches; the tester
cannot tell the two apart. Do not "fix" `host-exit`.

Finally, install the snapshot cron — without it roughly half the review runbook
under *Reviewing a production run* is impossible. That section carries the cron
line, the `RETAIN_DAYS` knob and the execute-bit trap.

### Wiring Seekr to it

In Seekr's `.env` (see `env.example` for the full text of each):

| Key | Value |
| --- | --- |
| `PROXY_URL` | `http://100.64.10.14:3128` |
| `RATE_LIMIT_PROFILE` | `proxy` — one lane per upstream IP, each throttled at that source's per-IP floor |
| `PROXY_IP_COUNT` | **must EQUAL the real number of distinct exit IPs** |

`PROXY_IP_COUNT` is the one that needs care. Production ran a pool measured at
**13**; this stack offers **15** (12 lanes + `la1` + `la2` + `host-exit`). Setting it above the
real count over-subscribes — two lanes share one IP at twice its rate, which is
the ban risk the whole design exists to avoid — while setting it below merely
idles IPs. So 13 is the safe direction: deploy at 13, then raise it to 15 only
once `/status` has shown `distinct_exit_ips: 14` on a settled stack. Seekr
applies it at restart.

The three rotating-residential endpoints (`auau`, `au-stream`, `hng`) return a
different address per request, so they neither collide with a lane nor bind to a
per-IP limit; they do not change this arithmetic.

### Updating a live deployment

| Change | What it takes |
| --- | --- |
| manager code | `./build_manager.sh`, then `docker compose up -d --no-deps --pull always rotator-manager`. Does not disturb a single tunnel: state persists, `reconcile_lanes` re-adopts the on-disk confs, and the sweep restarts its pass from the top of `endpoints.txt`. |
| a cadence or policy knob | **`manager/config.yaml` is baked INTO the image** (`COPY config.yaml /app/config.yaml`) and is *not* bind-mounted — editing it on the host does nothing. Either rebuild and push, or override with a `ROTATOR_*` environment variable on the service, which needs no rebuild. |
| `endpoints.txt` | bind-mounted read-only and re-read **when each sweep pass starts** (`loop.py:_load_sweep_hosts`), so an added endpoint enters the pool at the next pass — up to an hour — with no restart. Removing one stops it being probed, but a lane already on it keeps running it until it fails or is upgraded away. |
| `wg0.conf` (key rotation) | see below |
| `lane_count` | three files must move together — `haproxy.cfg` hard-codes 14 `server` lines and `docker-compose.yaml` 14 services. Changing only `ROTATOR_LANE_COUNT` leaves HAProxy sending production traffic to lanes the manager no longer manages. |

Stopping the stack cleanly — and why `-t 90` rather than `-t 30` — is under
*Operating → Stopping*. A clean stop is what releases the provider-side
sessions, so it matters whenever production wants the IPs back.

**After a host reboot** every service carries `restart: unless-stopped`, so the
stack comes back on its own with the Docker daemon; `rotator-init` re-runs and
creates nothing, since all 15 confs already exist. Nothing is lost: the confs
are the lane assignments and `reconcile_lanes` re-adopts them. An *unclean*
reboot is different only on the provider's side — no `wg-quick down` ran, so
those sessions time out rather than closing, and lanes may take a few minutes to
settle while the old sessions expire.

The compose project takes its name from this directory, so the network is
`ip-rotator_default` — that is the network to attach to when you want to reach
`rotator-manager:9101` or a lane's `vpnN:8888` from a throwaway container.

## How the WireGuard configs are generated

`vpn-confs/wg0.conf` is a complete, working WireGuard config that happens to
name one endpoint. It is the only file you maintain by hand:

```ini
[Interface]
PrivateKey = <one key, shared by every endpoint>
Address    = 172.16.114.33/32
DNS        = 10.8.8.8

[Peer]
PublicKey  = <the provider's key>
AllowedIPs = 0.0.0.0/0
Endpoint   = grc.vpn-provider.example:51820
```

`wgconf.render_conf` copies **every line of it verbatim except `Endpoint`**, and
prepends one provenance comment. Key material, `Address`, `DNS`, `AllowedIPs`,
ordering and whitespace all survive unchanged, which is what keeps a key
rotation a one-file edit:

```ini
# managed by rotator-manager - endpoint chosen 2026-08-29T14:38:26Z, score 0.00
[Interface]
...
Endpoint = de-dus1.vpn-provider.example:51820
```

The port is always **51820** (`render_conf`'s default; no caller overrides it),
so `endpoints.txt` holds bare hostnames. A template with no `Endpoint =` line is
refused rather than silently rendered. Writes are `write .tmp` → `fsync` →
`os.replace`, so a lane container never reads a half-written conf.

Three things generate or rewrite a conf, and only these three:

| Who | When | Which file |
| --- | --- | --- |
| `rotator-init` (`--bootstrap`) | once, before the lanes start | any `wgN.conf` that does not exist, plus `wg-probe.conf` |
| `Swapper` | a lane is being replaced | that lane's `wgN.conf` |
| `Prober` | each sweep probe | `wg-probe.conf` only |

**Bootstrap only creates what is missing.** For each lane 1..`lane_count` it
skips an existing conf (recording the endpoint that conf already names), then
prefers the endpoint `rotator-state.json` remembers for that lane, and only
falls back to round-robin over `endpoints.txt` if there is nothing to remember.
`wg-probe.conf` is seeded onto an endpoint **no lane holds** — the shared-keypair
invariant applies at cold start too, and a probe sharing a server with a live
lane would look exactly like a flaky endpoint.

**The conf on disk, not the state file, is the truth.** On every start
`reconcile_lanes` reads each `wgN.conf` and adopts its `Endpoint` as what that
lane is running, clearing `exit_ip` until the next verify proves it. That is why
copying a state file between hosts is safe, and why hand-editing a `wgN.conf`
while the stack is up is not: the manager will adopt your edit on its next
restart without the lane's container having been restarted to match it.

### Rotating keys

Reasoned from the source, not yet performed on a live stack:

1. Stop the stack (`docker compose stop -t 90`) so the old sessions close.
2. Edit `vpn-confs/wg0.conf` — new `PrivateKey`, `PublicKey`, `Address` as the
   provider issues them. Leave `Endpoint` alone; it is a placeholder.
3. `rm wireguard/wg*.conf` — **this is the step that is easy to miss.** Bootstrap
   skips confs that already exist, so without the delete every lane keeps
   running the old key until something happens to swap it, and a swap is the
   only other thing that re-renders from the template.
4. `docker compose run --rm rotator-init` — the lanes come back on the endpoints
   `rotator-state.json` remembers, so the pool shape is preserved across the
   rotation.
5. `docker compose up -d`, then confirm `distinct_exit_ips` returns to 14.

### Changing the endpoint list

`endpoints.txt` is one hostname per line; blank lines and `#` comments are
skipped. It is re-read at the start of each sweep pass, so additions need no
restart — they simply wait for the next pass. Two cautions:

- Bootstrap needs at least `lane_count` endpoints **plus one** for the probe, or
  it raises rather than starting with the invariant broken.
- A materially different list invalidates the census. Re-run the
  `docker-compose.census.yaml` overlay and `census.py` before trusting the pool
  size again — the current verdict (`comfortable`: 42 usable endpoints, 40
  distinct exit IPs, 26 spare above `lane_count`) is specific to the list in
  place on 2026-08-29.

## Configuration

Precedence is **shipped defaults < `manager/config.yaml` < environment**. Every
field of `Config` is settable as `ROTATOR_` + the field name upper-cased
(`lane_count` → `ROTATOR_LANE_COUNT`), and an unknown key in the YAML is an
error rather than a silent no-op. Since the YAML is baked into the image, the
environment is the only way to change a knob without a rebuild — which is
exactly what `docker-compose.census.yaml` does with
`ROTATOR_SWEEP_INTERVAL_SECONDS=0`.

The knobs most likely to matter on a new host:

| Key | Default | Why you would touch it |
| --- | --- | --- |
| `lane_count` | 12 | must match `haproxy.cfg` and the compose services — see the table above. **Lowering it is not enough on its own to retire a lane**: see *Static lanes* below. |
| `static_lanes` | `[la1, la2]` | HAProxy servers backed by permanent operator-owned configs. Verified but never swapped. Empty disables the cadence. See *Static lanes* below. |
| `startup_grace_seconds` | 120 | both reactive cadences hold fire this long after start. Must outlast a handshake (87 s measured worst case) and stay well under `verify_interval_seconds`. |
| `sweep_interval_seconds` | 3600 | 0 means "sweep continuously" — the census overlay, not a production setting |
| `sweep_batch` | 1 | **leave it at 1.** A dead endpoint costs the full `probe_verify_seconds`, so a larger batch blocks `tick_fast` for minutes — the exact problem the incremental sweep exists to prevent. |
| `cooloff_seconds` | 180 | a provider invariant, not a tuning knob; see *Two invariants that must not be removed* |
| `max_upgrades_per_hour` | 2 | caps opportunistic churn; failure-driven swaps ignore it by design |
| `allow_ipv6_exits` | `false` | **the address-family gate.** `false` = IPv4-only lanes; rotating endpoints are benched. `true` = accept both, bench lifted. See *Exit address family* below. |
| `exit_samples` | 3 | trace fetches per probe. `check_exit` already took 3 for the median latency; the rotation signal is free. |
| `exit_sample_budget` | 8 | samples a new endpoint accumulates before it stops bursting. Paid **once per endpoint**, not per pass. |
| `rotation_distinct_threshold` | 3 | distinct addresses that make an endpoint rotating on accumulated evidence. 3, not 2 — a server re-addressed once is not a pool. |
| `rotating_list_path` | `/state/endpoints-rotating.txt` | the operator's list. Under `/state` because `/vpn-confs` is mounted read-only and holds the private key. |

Paths (`state_path`, `wg_dir`, `template_path`, `endpoints_path`,
`haproxy_socket`) are container-side and match the compose mounts. Changing one
without changing the corresponding mount will start a manager that quietly
manages nothing.

`ROTATOR_BIND_IP` is **not** one of these — it is read by compose, not by the
manager, and sets the host address both published ports bind to.

## Static lanes — permanent operator-owned exits

`la1` and `la2` are HAProxy backends whose WireGuard configs the operator owns
and the manager never touches. They live in `vps-confs/`, are **never
regenerated**, and are never swapped onto another endpoint. They leave the
load-balancing pool only while they are actually down.

They cannot join the endpoint pool: every rotator lane is rendered from the one
`vpn-confs/wg0.conf` template, sharing a single keypair and `Address` with only
the `Endpoint` line varying. A VPS config carries its own key material, so no
endpoint selection could ever produce it.

### Why the manager checks them at all

HAProxy checks every backend with `GET http://www.google.com/generate_204`
through tinyproxy. That proves tinyproxy is alive and *something* reached the
internet. It does **not** prove the traffic left through the tunnel — the
`proxy-vpn` entrypoint falls back to direct egress when its config is missing,
which on 2026-08-29 had all 14 lanes silently egressing as the host with every
healthcheck reporting healthy.

HAProxy cannot be made to check them harder in place: health-check parameters
(`option httpchk`, `http-check send`, `http-check expect`) are **per-backend,
not per-server**, so a stronger check would apply to all 15 backends at once.

So `StaticLaneMonitor` (`manager/staticlanes.py`) runs `check_exit` against
`http://la1:8888` on the `verify_interval_seconds` cadence, inside
`tick_verify`'s interval guard. That proves four things `generate_204` cannot:
the exit address is really the VPS (status `leak` fires when it equals the
host's own egress); MusicBrainz specifically answers; Discogs answers and
reports its per-IP budget; and the exit is IPv4.

| Event | Action |
| --- | --- |
| Confirmed failure (after `verify_failure_confirmations`) | `set server state <la> drain` |
| A check passes while drained | `set server state <la> ready` |
| Manager startup, before the first check | forced `ready` |

`drain` is an **administrative** state and outranks HAProxy's health check, so
a manager that died holding a lane drained would strand it out of rotation with
HAProxy insisting it is fine. The forced `ready` at startup is what closes that.

**That startup command can legitimately fail**, and how the failure is recorded
is load-bearing. `rotator-manager` depends on `haproxy` with `service_started`,
not healthy, so the admin socket may not be bound yet. The monitor therefore
tracks `applied` — *the state HAProxy is known to hold* — as `"ready"`,
`"drain"` or `None` for unknown, and issues a command whenever the state it
wants differs from that. A failed command sets it back to `None`.

It is deliberately **not** a boolean, and the first version got this wrong. A
bool conflates "what I want" with "what HAProxy has", and the two diverge
exactly when a command fails. Recording a failed startup `ready` as
`drained = True` fixed the recovery direction and broke the other one: a later
failing check found `drained` already true, skipped the drain, and left a
**broken lane serving production traffic** while `/status` reported it drained.
Unknown is neither state, so it retries in whichever direction the next check
calls for.

**The command is re-asserted every tick, not only on change.** HAProxy's admin
states live in its process, not on disk, so a restarted HAProxy comes back with
every server `ready` — and the manager cannot observe that. Issuing the command
only when the desired state changed would leave a drained, broken lane back in
rotation until the desired state changed again, which for a permanently broken
lane is never. Re-asserting also heals a command lost to a transient socket
error, or one overridden by hand. It costs one line on a unix socket per lane
per verify interval. `applied` still gates the *log*, so a lane that stays
broken warns once rather than every five minutes.

A consequence worth knowing: **the manager owns these two servers' admin
state.** Setting `la1` to `drain` or `maint` by hand will be overridden within
one verify interval. Stop the manager first if you need to hold one out
manually.

### Two invariants

**Nothing about a static lane is written to `State`.** `scoring._eligible`
iterates `state.endpoints`, so a record there would make `la1` a candidate
*rotator* endpoint and could put `Endpoint = la1:51820` into a lane conf;
`state.lanes` is iterated by `tick_fast` and `tick_verify`, which would try to
swap it. Health is in-memory and rebuilt on restart — the forced `ready` plus
the next check re-establish it within one verify interval.

**The check does not reuse `loop._verify_once`.** That one passes
`state.samples_for(host)`, which returns the `exit_sample_budget` admission
burst *forever* for a host that never records samples. The burst exists to
identify a rotating residential pool before it can win a lane; a static lane is
never assigned and never benched, so it would buy nothing and cost 8 trace
fetches per lane per interval, permanently.

### `/status`

`static_lanes` carries name, status, exit IP, drained, consecutive failures,
last-checked and detail. `static_exit_ips` counts their distinct addresses and
is deliberately **not** folded into `distinct_exit_ips` or `lane_count`, which
are derived from `state.lanes` and mean "rotator lanes".

### Lowering `lane_count` requires the prune

`bootstrap` and `reconcile_lanes` iterate `range(1, lane_count + 1)`, but
**`tick_fast` and `tick_verify` iterate `state.lanes` — the whole persisted
dict.** So dropping `lane_count` does not retire a lane on its own; lane
records above it survive in `rotator-state.json` and keep working:

- `tick_verify` probes `http://vpn13:8888`, a container that no longer exists,
  gets `dead`, and `record_probe` charges a penalty against an innocent
  endpoint every 5 minutes, climbing the ladder to 24h and corrupting what
  `census.py` reads.
- A stale `exit_ip` colliding with a live lane then fires
  `_replace(13, "duplicate-unverified")`, writing `wg13.conf` and restarting a
  container that is not there.
- `tick_fast` is the quiet one: `server_status("vpn13")` finds no row and
  returns `UNKNOWN`, which is never `DOWN`.

`reconcile_lanes` therefore drops and logs any lane record above `lane_count`
before the first tick (`pruned N lane record(s) above lane_count 12`). Endpoint
records are untouched — the state file is a cumulative accumulator and the
prune removes lanes, not evidence.

## Lane DNS

**`PROXY_DNS` is the resolver setting. A `DNS =` line in a WireGuard conf is
not** — and this is measured against the real image, not inferred. The
entrypoint does:

```sh
grep -vi '^[[:space:]]*DNS[[:space:]]*=' "$WG_CONF" > "$runtime_conf"  # stripped
wg-quick up "$runtime_conf"
echo "nameserver ${PROXY_DNS:-1.1.1.1}" > /etc/resolv.conf             # after the tunnel
```

So the `DNS = 10.8.8.8` the template used to carry **never had any effect** —
it was stripped on every start, and every lane resolved via `1.1.1.1` through
the tunnel. The line is gone from the template now because dead config that
reads like a live setting is worse than none.

Every tunnelled service sets `PROXY_DNS: 127.0.0.11`, so lookups go to Docker's
embedded resolver, which forwards to the **host's** resolvers — Tailscale's, on
the production box.

**It has to be `127.0.0.11` and not Tailscale's own address.** Measured inside a
running lane on 2026-09-02:

```
$ ip route get 100.100.100.100
100.100.100.100 dev la1 table 51820 src 10.66.66.2     # into the tunnel
$ ip route get 127.0.0.11
local 127.0.0.11 dev lo table local src 127.0.0.1      # never leaves
```

`AllowedIPs = 0.0.0.0/0` captures MagicDNS's `100.100.100.100` and sends it down
the tunnel, where it times out — `nslookup musicbrainz.org 100.100.100.100`
inside a lane returns `connection timed out; no servers could be reached`.
Setting `PROXY_DNS` to it would break DNS on every lane at once. Loopback is
the one address wg-quick's routing cannot capture.

Two things that look like they depend on this and do not:

- **Endpoint resolution.** `wg-quick` runs *before* `resolv.conf` is rewritten
  — deliberately, per the entrypoint's own comment: providers often use
  split-horizon DNS for the endpoint hostname, and resolving it through a
  different resolver would send handshakes to the wrong server.
- **The A-record tell.** `loop._ensure_resolved` runs in the manager container,
  which mounts no WireGuard config.

**The tradeoff.** Lookups now leave via the host rather than the tunnel — the
"DNS leak" the image's default of `1.1.1.1` was chosen to avoid. That is
deliberate: the operator wants the tailnet's DNS. The connection itself is
unaffected and still egresses through the tunnel, and the Cloudflare trace
reports the *connection's* source address regardless of which resolver answered.

`host-exit` is left on the image default: it has no tunnel, so its DNS never
went through one.

### Applying a template change to lanes already running

`render_conf` copies the template verbatim except the `Endpoint` line, so
existing `wireguard/wgN.conf` files keep whatever the template said when they
were written and only pick up a change when next swapped. To apply one now:

1. `docker compose down` — deleting bind-mounted files under running
   containers is the thing to avoid.
2. Delete every `wireguard/wg*.conf`, including `wg-probe.conf` and, on a host
   that ran at `lane_count` 14, `wg13.conf` and `wg14.conf`.
3. **`docker compose up rotator-init`** — on its own, and wait for it to exit 0.
4. `docker compose up -d`.

**Step 3 is not optional, and skipping it fails in a confusing way.** Going
straight to `up -d` with the confs deleted makes `rotator-init` die with
`IsADirectoryError: '/wireguard/wg1.conf'`, and then every lane restart-loops on
its `depends_on`. The `depends_on: rotator-init: service_completed_successfully`
does **not** protect you: Compose **creates** all containers before starting
any, and creating a container whose bind-mount source is missing is what makes
Docker create a **directory** at that path. By the time `rotator-init` runs,
thirteen directories are already sitting where its files should go. Measured
2026-09-02, doing exactly this.

Bringing `rotator-init` up alone creates no lane containers, so nothing else can
claim those paths first. Same reason a genuinely fresh host must run it before
the first full `up`.

`bootstrap` re-renders each missing conf from `state.lanes[lane].endpoint`
before falling back to seeds, so **endpoint assignments are preserved, not
reshuffled** — verified on 2026-09-02, all 12 lanes came back on the endpoints
they held. It iterates `range(1, lane_count + 1)`, so 13 and 14 are not
recreated and their endpoints return to the candidate pool.

## Exit address family, and rotating endpoints

**MusicBrainz has no IPv6 service.** A lane egressing over v6 fails every MB
request while a reachability check aimed anywhere else calls it perfectly
healthy, so `allow_ipv6_exits` defaults to `false` and the lanes are IPv4-only.
Set it `true` to accept both families; nothing else has to change.

The endpoints that serve IPv6 are the same three that **rotate**: `auau`,
`au-stream` and `hng` are residential exit pools that hand out a different
address per request. That is what makes a per-request family check useless on
its own — such an endpoint can verify on a working IPv4 address at the moment it
wins a lane and serve IPv6 on the very next request. So the manager classifies
the *behaviour*, not the single address it happened to see.

### The four signals

An endpoint is flagged `rotating` by any one of these. All are **sticky**: a
rotating pool answering one tidy address proves nothing about the next request,
so nothing here is cleared by a later clean probe.

| Signal | What it means | When it fires |
| --- | --- | --- |
| `within-probe` | two different addresses inside ONE probe | first probe, usually |
| `off-a-record` | the exit is not among the endpoint's own A records | first successful probe |
| `ipv6` | any IPv6 address observed | whenever it happens |
| `distinct-exits` | ≥ `rotation_distinct_threshold` distinct addresses accumulated | over hours |

`off-a-record` is the earliest and cheapest. Measured across the live pool: of
the 43 endpoints holding both a measured exit and A records, **40 egress from
their own A record and the 3 that do not are exactly the known pools** — zero
false positives, on two independent runs. One caveat for a future pool: this is
measured against a single provider, and a genuinely multi-homed or NAT-ed server
would trip it honestly. Every entry carries its reason, so that is visible at a
glance rather than being a mystery bench.

### What a flag does, and does not do

A rotating endpoint is **never assigned a lane** while `allow_ipv6_exits` is
false, and a lane found holding one is replaced (reason `rotating`, or `ipv6`
when the verify itself came back v6). Neither reason is in
`swap.ROLLBACK_REASONS` — rolling back would reinstate exactly what was removed.

It is **not** penalty-boxed, and this matters: an `ipv6` verdict is deliberately
neither a success nor a failure. A penalty makes `is_available()` false, which
makes the sweep skip the endpoint, which would end the very watching this
feature exists to do. Flagged endpoints stay in `endpoints.txt`, are swept every
pass, keep their reliability counters and keep their census row — so a provider
re-homing one onto a fixed datacentre address shows up as `probes_since_rotation`
climbing.

Read that counter carefully, though: it stays at **0** for as long as a signal
keeps firing, and `off-a-record` fires on *every* probe while the exit is not
the endpoint's own A record. So 0 does not mean "just flagged" — it is the
normal reading for a still-rotating endpoint. `last_signal_at` is the freshness
field; `probes_since_rotation` only starts climbing once the endpoint stops
tripping every signal, which is exactly the re-homing case.

Two other columns mean less than their names suggest, so they say so:
`exits_counted` is exact up to the retained-address cap and an over-estimate
beyond it (an evicted address seen again is counted twice), and `last_ok_exit`
is the last address that *passed* a probe — measured live on 2026-09-01 the file
read `203.0.113.11` while the most recent probe had seen `203.0.113.12`.

Nothing lifts a flag automatically. `probes_since_rotation` and `last_signal_at`
are the evidence for that decision, not the decision:

```bash
# Stop first -- a live manager overwrites the file within ~30s. See Stopping.
sudo docker stop -t 90 ip_rotator-manager
sudo jq '.endpoints["auau.vpn-provider.example"] |= (.rotating = false
  | .rotating_reason = null | .rotating_since = null | .last_signal_at = null
  | .exit_ips_seen = [] | .distinct_exits = 0 | .exit_off_a_record = false)' \
  state/rotator-state.json > /tmp/s.json && sudo mv /tmp/s.json state/rotator-state.json
sudo docker compose up -d rotator-manager
```

### The list

`state/endpoints-rotating.txt` is rewritten after **every completed sweep pass**
— re-derived from the whole pool, never appended, so a re-homed endpoint drops
out of it on its own. It is tab-separated with a comment header, so the whole
recipe for feeding these endpoints to something else is:

```bash
grep -v '^#' state/endpoints-rotating.txt | cut -f1
```

The same data is on `/status` as `rotating_endpoints`, next to
`allow_ipv6_exits` so the mode that explains the bench is beside the list.
`census.py` marks these rows `ROTATING (reason)` and — deliberately — never
drops them: they are the candidates to re-point at idle VPS capacity or hand to
another project. They are also excluded from the census's "verdict incomplete"
gate, since an endpoint benched for IPv6 records neither a success nor a failure
and would otherwise hold that verdict open forever.

### Cost of the burst

A new endpoint's probes take `exit_sample_budget` trace samples instead of
`exit_samples` until the budget is filled — 5 extra fetches, **once per
endpoint**, never per pass. Against the measured latency distribution (p50
106 ms, p90 264 ms, max 1082 ms) that is +0.5 s typically and +5.4 s worst case,
on a probe that already costs a container restart plus a 10 s settle and up to a
45 s retry budget. A fetch that fails during the burst fails the probe like any
other: at that point it is evidence about the endpoint, not noise.

## Operating

```bash
# What is each lane doing right now?
curl -s http://100.64.10.14:9101/status

# What would the manager change, without changing anything?
docker compose run --rm rotator-manager --dry-run

# Independent check that does not trust the manager's bookkeeping
python IP-Tester.py
```

The status server serves exactly two paths — `/status` (also at `/`) and
`/healthz`, which is a bare `{"ok": true}`. Everything else is a 404. It is
read-only, unauthenticated, and bound to the tailnet address only.

| `/status` field | Means |
| --- | --- |
| `lane_count` | lanes the manager is actually managing — **not** the configured `lane_count` if reconciliation adopted fewer |
| `distinct_exit_ips` | distinct `exit_ip` across those lanes, ignoring nulls. `host-exit` is not a lane and never counts. |
| `lanes[].state` | `ready` \| `drain` \| `failed`. A lane left `drain` is one a swap could not complete — it is out of the backend deliberately. |
| `lanes[].exit_ip` | `null` until the first verify proves it; it is cleared on adoption, not assumed |
| `lanes[].score` | that lane's *endpoint*'s score, `0.0` for an endpoint with no successful probe |
| `recent_swaps` | the last **20** only; the state file keeps 200 (see the retention table below) |
| `upgrades_last_hour` | against `max_upgrades_per_hour`; failure-driven swaps are not counted here |
| `endpoints_known` | endpoints with any recorded probe. `0` on a cold start means no lane can yet be replaced. |

`distinct_exit_ips` in `/status` should equal `lane_count`. If it is lower, two
lanes share an egress address — since Discogs rate-limits per source IP, a
duplicate is a silently lost lane, and the manager will move one of them.

### Stopping

`docker compose stop` is clean: the manager handles SIGTERM, finishes the phase
it is in, persists state and exits **0**. Confirm that — a manager that exits
**137** is being SIGKILLed, which until 2026-08-30 it always was. It runs as
PID 1, and the kernel does not apply default signal dispositions to PID 1, so
an unhandled SIGTERM is *discarded* rather than fatal; every stop waited out
the full grace period and threw away the tick in progress. Nothing corrupted —
`save()` is an atomic replace — but nothing was gained by waiting either.

`stop_grace_period` is 90s because the phase in flight may be a probe (a
container restart plus up to `probe_verify_seconds`). Both cases have now been
measured, and the spread is the whole reason for the 90s:

| where the SIGTERM landed | time to exit |
| --- | --- |
| between hosts / in the poll sleep | **17 ms** |
| inside a sweep probe (`kr`, 2026-08-30 06:54:58) | **56.7 s** |

The 56.7s case is the one that matters: the manager finished the probe it was
in, recorded the result, then exited 0. **The documented `-t 30` would have
SIGKILLed it**, so use `-t 90` — or rely on `stop_grace_period`, which compose
applies on its own.

Lane containers should each exit `0` too — that is what proves `wg-quick down`
ran and the provider-side sessions closed rather than timing out, which matters
because all 65 endpoints share one keypair and a 15-connection budget.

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

## Backend hostname re-resolution

`haproxy.cfg` has a `resolvers docker` section pointed at Docker's embedded
resolver, and **every** `server` line carries
`resolvers docker init-addr libc,none`. Without it HAProxy resolves each
`server <name> <name>:8888` exactly once, at config-parse time, and keeps that
address for the life of the process.

That is not merely stale — it is dangerous, because Docker **reuses** a stopped
container's IP. Measured 2026-09-02 during the static-lane drive:

1. `la1`'s container was stopped.
2. Docker freed its address, `172.20.0.5`.
3. The sweep restarted the probe container, and it was given `172.20.0.5`.
4. HAProxy went on reporting `la1` as **UP** with `check_status=L7OK` — it was
   health-checking the probe, and would have routed production traffic into it.

The probe is deliberately absent from the backend and must never carry
production traffic; it would also have had its own measurements contaminated.
`test_probe_is_not_in_the_haproxy_backend` cannot catch this, because the
config was innocent — the *binding* drifted at runtime.

**The static lanes make this far more reachable.** Nothing ever restarts
`la1`/`la2` — that is the whole point of them — so a stopped one stays stopped
and its address stays reusable indefinitely. A vpn lane's exposure is short only
because the manager restarts it quickly.

The `hold` values are deliberately short (10s): the objective is to *notice* a
name that stopped resolving, and long holds would preserve exactly the stale
mapping the section exists to end. `init-addr libc,none` lets HAProxy **start**
when a name does not resolve yet — it logs `could not resolve address 'la1',
disabling server` and boots — instead of refusing to start, which is what makes
bringing up part of the stack possible.

**What caught it anyway:** the manager's own check resolves `http://la1:8888`
per request, so it saw the truth while HAProxy did not, and drained the lane.
For four minutes HAProxy said `UP` about a container that was not running.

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

**Survived a 9-hour soak (2026-08-29 → 30) without a single provider-side
disconnect.** 14 lanes plus the probe held 15 tunnels throughout,
`distinct_exit_ips` stayed 14/14, and the only three swaps were genuine
endpoint failures. That is evidence the budget and the cool-off are *not*
being violated at this cadence — it is **not** a measurement of where the
limits actually are, so the caution above stands for any change that raises
concurrency or shortens the cool-off. The census findings are in
`docs/superpowers/handoffs/2026-08-29-ip-rotator-census-handoff.md` §0.1.

## Reviewing a production run

Two records exist, and a review wants both.

**The log** carries one line per probe. Until 2026-08-30 it did not — it held
lifecycle, swaps and warnings only, and the 2026-08-29 soak produced 13 lines
in 8 hours, from which you could see that a lane was replaced but never what
led up to it. Every probe now logs through the one funnel all four call sites
share (`State.record_probe`), as a JSON object with structured fields:

```bash
# Reconstruct one lane's history, newest last
docker logs ip_rotator-manager 2>/dev/null \
  | jq -c 'select(.event=="probe" and .lane==9)
           | {ts, host, status, detail, penalty_level, penalty_until}'

# Which endpoints fail most, and how
docker logs ip_rotator-manager 2>/dev/null \
  | jq -r 'select(.event=="probe" and .status!="ok") | "\(.host)\t\(.detail)"' \
  | sort | uniq -c | sort -rn | head
```

The `2>/dev/null` matters: `docker logs` merges the container's stderr into its
own stderr, and only stdout is JSON. Dropping it keeps a Python traceback from
killing the pipe at exactly the moment you most want to read the log.

`context` distinguishes the three paths — `sweep` (a candidate being screened),
`lane-verify` (a live lane failing under traffic) and `swap-verify` (the probe
that decides a replacement) — and `lane` is set for the latter two. The line
also carries the penalty it just applied, which is what actually took the
endpoint out of the pool.

**`rotator-state.json`** is the other half, and it is a *snapshot* —
it holds current state, not history. `success_count` and `fail_count` are
monotonic (`state.py:record_probe` only ever increments them), so **diffing two
snapshots gives the exact per-endpoint failure rate over the interval between
them**. `diff_snapshots.py` does that — the companion to `census.py`, which
classifies the pool as it stands while this says what changed:

```bash
python diff_snapshots.py --dir state/snapshots            # whole run
python diff_snapshots.py --from A.json.gz --to B.json.gz  # one window
```

Take the snapshots on a cron:

```bash
# Debian 13. $ROTATOR replaces the checkout's tools/ip-rotator path. Run it as
# a user that can read state/rotator-state.json -- the manager writes that as
# root through the bind mount.
0 * * * * $ROTATOR/snapshot-state.sh
```

This repo is developed with `core.filemode=false`, so the execute bit does not
survive a Windows-side commit. Either commit it explicitly with
`git update-index --chmod=+x tools/ip-rotator/snapshot-state.sh`, or
`chmod +x snapshot-state.sh` once on the server — otherwise the cron entry
above fails with nothing but a permission error.

Hourly is ample — state is persisted every tick (`fast_poll_seconds: 30`).
Each snapshot is ~4 KB gzipped, so 30 days costs ~3 MB. `RETAIN_DAYS` (default
30) prunes older ones; `SNAPSHOT_DIR` defaults to `state/snapshots/`, which is
already gitignored. Reading the file needs no coordination with the manager:
`save()` writes a `.tmp` and `os.replace()`s it, so a reader never sees a torn
file.

**Three retention windows bound how far back a review can see. A review that
ignores them silently sees less than it thinks.**

| record | holds | set by |
| --- | --- | --- |
| container log | `20m × 5` = 100 MB ≈ **45 days** at ~2.2 MB/day | `docker-compose.yaml` |
| snapshots | `RETAIN_DAYS`, default **30** | `snapshot-state.sh` |
| swap log in the state file | last **200** swaps | `SWAP_LOG_LIMIT`, `state.py:21` |

`/status` exposes only the last 20 swaps. At the measured rate — 3 swaps in the
9 h census, ~8/day — 200 entries is roughly **25 days**, but a churn burst rolls
it far faster: the 08-29 lane 8 sequence ran 5 swaps in 10 minutes. The
snapshots cover that, since each carries its own trailing 200.

To hand a run off for review:

```bash
cd "$ROTATOR"
docker logs ip_rotator-manager > /tmp/rotator-manager.log
tar czf "rotator-review-$(date -u +%Y%m%d).tar.gz" \
    state/snapshots manager/config.yaml -C /tmp rotator-manager.log
```

`config.yaml` is included because the cadences it sets are what the numbers
have to be read against.

Both changes need the stack restarted to take effect, and probe logging needs a
manager image that contains it. **The manager is pulled, not built here** — it
ships as `registry.example/ip-rotator-manager:latest`, so a code change reaches a
running stack only after `./build_manager.sh` has pushed it:

```bash
./build_manager.sh                                    # build + push
docker compose up -d --no-deps --pull always rotator-manager
```

A run started before that carries neither change, so the review window begins
at the restart, not at whenever the stack came up.

## Tests

```powershell
.venv\Scripts\python.exe -m pytest tools/ip-rotator/tests/ -v
```

All offline, against fakes. One test needs `socket.AF_UNIX` and so skips on
Windows while running in the container.
