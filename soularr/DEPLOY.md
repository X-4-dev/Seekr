# Deploying a download stack into the fleet

How to stand up an additional download stack — a second slskd + Soularr + media tree,
on its own host, with its own Soulseek account and its own exit IP — and how to take one
down again.

A **stack** is the unit of throughput. Soulseek permits one live session per account and
peer diversity is bounded by your exit IP, so downloading faster means more stacks, not
more threads. Everything else stays single: one collection, one importing beets, one
`seekr scan` root.

This is the operator's runbook. `README.md` explains what the settings *mean*; this
explains the order to do things in and what each step proves.

---

## State of proof

| | |
|---|---|
| **Proven live** | The compose shape, the four `config.ini` deltas, beets-config seeding and its `-l` probe, self-registration (including a genuine `docker stop` departure), the fan-out, the panel readings, clean-stop and SIGKILL claim behaviour, and PN gathering two real `/completed` trees into one destination — all against a two-stack test environment. |
| **NOT proven** | PN's `Sources` over **SSH**: the test environment has no sshd, so PN was driven through its Local transfer seam. The config *shape* is the same and is unit-tested; the WinSCP session handling per source is not exercised anywhere yet. Watch step 3's verification closely. |
| **Not yet run** | This has not been run in production. When you run it, fix this file wherever reality differed. |

---

## What this delivers, and what it does not

A second server, a second Soulseek account, a second IP. That is the whole point —
throughput and peer-set diversity come from the account and the IP, not from the
software.

It does **not** change the collection, the importing beets, `seekr scan`, or
`remove_wanted_on_failure`. One collection, one importing beets, one scan root.

---

## Prerequisites

Have all five before starting. Four of them cannot be improvised halfway through.

1. **A second host**, reachable on the tailnet, with Docker and Docker Compose.
2. **A second Soulseek account.** Soulseek has no registration step — slskd claims an
   unused username on first login — so this is just a username nobody has taken and a
   password you choose. **It must differ from every other stack's account:** Soulseek
   permits one live session per username, so two stacks on one account do not run
   slowly, they disconnect each other in a loop.
3. **A media tree on that host** for `/media/completed`, `/media/slskd_downloads`,
   `/media/to_review`, `/media/duplicates`, `/media/beets_staging` — and
   `/media/discarded` if you turn on `[Import] discard_weak_matches` — all under
   **one** parent mount, so moves between them are renames rather than cross-mount
   copies. `beets_staging_dir` in particular *requires* one mount point: two separate
   bind mounts of sibling host directories report the same `st_dev` and still fail
   with `EXDEV`. The discard path moves whole albums too, so a cross-device
   `discard_dir` turns every disposal into a copy — and a failed move leaves the
   album parked, which is safe but means the feature quietly does nothing.
4. **PN's route to that host's `/completed`**: an SSH key it can use, plus the host key
   fingerprint (step 1 collects it). PN needs to read and delete under that path.
5. **The Seekr `SEEKR_API_KEY`**, and an **API key for this stack's own `/api`** — Seekr
   calls back to it on the fan-out's queue and command paths.

---

## Order of operations, and why

**Stack first, then read the registry, then check PN.**

- The stack registers *itself*, so there is no window in which it is listed but not
  running — but there is still no point looking at the panel before it has started.
- PN pointed at a `/completed` that does not exist yet reports a skipped source on every
  batch. That skip is named *with its reason* in the Assemble log rather than being read
  as an empty source, but it is still noise you do not need while the stack is being
  built.

---

## Step 1 — Stand the stack up

On the **new host**. This is `test-environment/docker-compose.yml`'s `slskd2` / `soularr2`
pair with production paths.

```yaml
services:
  slskd:
    image: slskd/slskd:latest
    container_name: slskd
    hostname: slskd
    environment:
      - TZ=Etc/UTC
      - SLSKD_REMOTE_CONFIGURATION=true
      - SLSKD_DOWNLOADS_DIR=/app/downloads
      - SLSKD_INCOMPLETE_DIR=/app/incomplete
      # The SECOND Soulseek account. These are slskd's own environment names,
      # and it logs "Logged in to the Soulseek server as <username>". If it does
      # not, put them in slskd.yml's soulseek: block instead -- do NOT leave it
      # half-configured, because slskd runs happily while logged out and every
      # search simply returns nothing.
      - SLSKD_SLSK_USERNAME=${SLSK_USERNAME}
      - SLSKD_SLSK_PASSWORD=${SLSK_PASSWORD}
    user: "1000:1000"
    volumes:
      - ./slskd:/app:rw
      - ./media/slskd_downloads:/app/downloads
      - ./slskd/incomplete:/app/incomplete
    restart: unless-stopped

  soularr:
    image: <the same Soularr image the other stacks run>
    container_name: soularr
    hostname: soularr
    environment:
      - PUID=1000
      - PGID=1000
      - TZ=Etc/UTC
      - DAEMON_MODE=true
      - SCRIPT_INTERVAL=300      # only read when DAEMON_MODE is false
      - API_ENABLED=true
      - DISCOGS_TOKEN=${DISCOGS_TOKEN}
    user: "1000:1000"
    # BIND THIS TO THE TAILNET ADDRESS, not to 127.0.0.1. Seekr dials the stack
    # at its advertise_url on the fan-out's queue and command paths; a loopback
    # publish registers successfully and then fails every one of those calls,
    # which reads as a network fault rather than as a compose mistake. The
    # test environment binds 127.0.0.1 because Seekr reaches it over the docker
    # network instead -- that is why this line differs from it.
    ports:
      - "<this stack's tailnet ip>:8265:8265"
    stop_grace_period: 60s
    volumes:
      - ./media:/media
      - ./soularr:/data
      # The SAME host directory slskd is given as /app/incomplete. slskd never
      # removes the <peer>/<folder> directories it makes there, so the reaper
      # sweeps the empty ones -- see `[Slskd] incomplete_dir` below. Leave the
      # mount out and that sweep is a silent no-op; nothing else changes.
      - ./slskd/incomplete:/incomplete
    depends_on:
      - slskd
    restart: unless-stopped
```

### The `config.ini` deltas

`soularr/config.ini` on the new host differs from an existing stack's in exactly four
places. Everything else — the media paths (the *container* paths are identical on every
stack on purpose), the beets settings, `remove_wanted_on_failure`, the window sizes — is
copied unchanged.

```ini
[Seekr]
host_url = http://<seekr, over the tailnet>:8001
api_key  = <the SEEKR_API_KEY>

# 1. THIS STACK'S NAME IN THE FLEET. Set it explicitly. The fallback is the
#    container hostname, which is correct but makes the fleet identity depend on
#    a compose field.
worker_name = <the new stack's name>

# 2. THIS STACK'S ADDRESS, AS SEEKR SHOULD DIAL IT. Setting this is what turns
#    self-registration on.
#
#    STATED, NEVER INFERRED. Docker rewrites every request's source IP to the
#    bridge gateway, so Seekr cannot derive it -- every stack would register at
#    one unreachable address and the fan-out would collapse onto a host that is
#    none of them.
advertise_url = http://<this stack's TAILNET ip>:8265

# 3. THIS HOST'S SSH HOST KEY. Declared for the PN pipeline, never used by
#    Soularr. Get it with
#        .\pn-pipeline.ps1 scan-hostkey -SshHost <this stack's tailnet ip>
#    and paste it UNCHANGED. It is -SshHost, never -Host: $Host is a read-only
#    automatic variable and a parameter of that name fails at call time.
#    Do NOT use `ssh-keygen -lf` either: it renders ed25519 as 256 bits where
#    WinSCP says 255, and the mismatch fails every gather. There is NO `SHA256:`
#    before the digest: WinSCP rejects that form.
ssh_host_key_fingerprint = ssh-ed25519 255 <digest>

[Slskd]
# 4. This stack's OWN slskd, and its own key.
api_key  = <the NEW slskd's api key>
host_url = http://slskd:5030

# Not a delta -- identical on every stack, and listed here only because it is
# newer than the other stacks' config files. The CONTAINER path the mount above
# publishes, NOT slskd's own /app/incomplete.
incomplete_dir = /incomplete
```

Also set the disk gate, in `[Download Settings]` — **not** in `[Seekr]`:

```ini
[Download Settings]
# ARM THE DISK GATE. It defaults to 0, which means OFF, and the shipped
# config.ini does not set it. Everything downstream that calls a missing PN
# source "tolerable" assumes this is armed; unarmed, the volume fills to zero
# bytes and slskd's writes start failing.
#
# Size it against the WINDOW, not the disk: the gate stops admission, and up to
# max_admitted_albums already-admitted albums keep writing into the headroom.
disk_headroom_gb = 50
disk_resume_gb   = 100
```

### Throughput settings — check these on EXISTING stacks too

These are not per-stack deltas; they are shared values whose shipped defaults
changed, and a stack that already has a `config.ini` will not pick them up.

```ini
[Download Settings]
# HOW MANY ALBUMS THIS STACK SEARCHES AT ONCE on the windowed path. Not
# search_workers -- that applies to the batch path and the inline refill only.
# Was 2, which against a 20-50 album window meant a claimed burst took ten-plus
# rounds of search timeout to admit and the window was never full.
#
# A continuous stream refuses to run at 1 (inline admission blocks the poll
# loop; MEASURED at 73s poll cycles in production) and raises itself to 2 with a
# warning. The stream logs its effective value at start:
#   "Admitting up to N album(s) at a time (enqueue_workers; ...)"
enqueue_workers = 8

[Daemon]
# The floor for the demand-driven claim loop's own retry. New work is claimed
# the moment the driver reports a window the backlog cannot fill, so this is
# only a backstop against a missed wake.
claim_poll_interval = 30
```

`wanted_refresh_interval` no longer governs throughput. It now paces only the
whole-wanted-list read that decides what has LEFT the queue, plus the periodic
folder-cache/config/stats maintenance. Leave it where it is.

### Seed the beets config before the first start

Soularr's `run.sh` seeds `$BEETSDIR/config.yaml` on **first boot only** and never
reconciles it afterwards, and the image's copy carries `directory: /processed`, a path
this layout does not mount. Copy a working stack's `soularr/beets/config.yaml` onto the
new host instead of letting `run.sh` seed it, then verify:

```bash
docker run --rm -v "$PWD/soularr:/data:ro" -e BEETSDIR=/data/beets \
  --entrypoint beet <the soularr image> -l /tmp/beetsprobe.db version
```

**`-l /tmp/beetsprobe.db` is load-bearing.** The config points beets' library at
`/data/musiclibrary.db` and this mount is read-only, so on a stack whose library does not
exist yet beets exits with `database file ... cannot not be opened` and prints no plugins
line — which reads exactly like a config with no metadata source.

**The plugins line must contain `musicbrainz`.** Since beets 2.12 that *is* the metadata
source; without it every album parks in needs-review at a 0% import rate.

**It should also contain `lyrics`, with a `lyrics:` block** (copy both from the image's
`beets/config.yaml`). Lyrics are fetched as each album imports, so they arrive in the tags.
A config seeded before that plugin existed lacks both; Soularr's startup drift check then
warns `plugins the image loads but this config does not: lyrics`. Without the block the
plugin still loads, but on upstream's default sources (LRCLib first) rather than
`[lrcmux, lrclib]`.

### Verification

```bash
docker compose up -d
docker compose logs slskd   | grep -iE "connected|logged in"
docker compose logs soularr | grep -E "joined the fleet|Claimed"
```

Expect `Logged in to the Soulseek server as <the new username>`, then
`joined the fleet as <name> at <advertise_url>`, then
`Claimed N album(s) from Seekr as <name>`.

---

## Step 2 — Nothing. The stack registers itself.

A stack with `advertise_url` set registers itself at startup
(`POST /downloader/workers/{name}/checkin`), re-asserts every 300 s, and checks out on a
clean shutdown. There is no operator `curl`.

> **THE OLD TRAP, ONE LAYER DOWN. It has not gone away — it has moved.** It used to be
> *"register every stack, not just the new one"*. It is now **"every stack must set
> `advertise_url`"**. `fleet.resolve_workers` returns registry rows only when at least one
> carries a `base_url`, and otherwise falls back to `SOULARR_URL` as a worker called
> `default`. So a stack that never sets `advertise_url` never registers, never gets a
> `base_url`, and **drops out of the fan-out entirely** while it goes on claiming and
> downloading. Proven live.
>
> A stack that *does* set it and has not joined yet is the safe case: it reads nothing and
> claims nothing until it joins, and says so on a countdown in its own log.

**Verification** — on the Seekr host, after starting the stack:

```bash
curl -s -H "X-API-Key: $SEEKR_API_KEY" http://127.0.0.1:8000/downloader/workers
curl -s -H "X-API-Key: $SEEKR_API_KEY" http://127.0.0.1:8000/downloader/status \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["worker_count"], sorted(d["workers"]))'
```

Every stack must appear with `has_api_key: true`, `has_instance_id: true`, `enabled: 1`, a
`host_key`, a `last_checkin`, and `departed_at: null`. `worker_count` must equal the number
of stacks running, with all of them reachable.

**If a stack is missing**, read its own log — it says exactly why, and a refused stack
exits, so it will not be on the panel to ask:

```bash
docker compose logs soularr | grep -iE "joined the fleet|REFUSED"
```

The three refusals you can actually hit, all 4xx and all fatal:

| What you see | Cause | Fix |
|---|---|---|
| `409 ... already held by a different installation` | Another stack holds this `worker_name`. | Give this stack its own `[Seekr] worker_name`. If this stack *is* the original and its `var_dir` was lost, `DELETE /downloader/workers/<name>` and restart it. |
| `422 base_url host '<name>' is a name, not a tailnet address` | `advertise_url` uses a DNS name. A name resolves to whatever DNS says at call time, so it is not a bound. | Use the `100.64.0.0/10` address, or add the name to the `SEEKR_CHECKIN_HOST_ALLOWLIST` setting. |
| `422 ... host key` | The fingerprint is malformed. | Re-run `scan-hostkey -SshHost <ip>` and paste the line byte for byte. |

**Do NOT `curl -X PUT` to fix a missing stack.** That writes a row the stack does not own,
and the stack will keep failing for the original reason. The PUT remains the operator's
tool for a deliberate override — see **Recovering a retired host** below — not a
workaround for a stack that will not register.

---

## Step 3 — Check PN. There is nothing to add.

**PN holds no per-stack configuration.** With `SeekrUrl` set in `config.psd1`, the pipeline
reads `GET /downloader/workers` before every Assemble and builds its entire source list
from it. Standing a stack up or down is `docker compose up -d` / `down`.

Per stack, PN derives what it needs and stores none of it:

| Fact | Where it comes from |
|---|---|
| `Name` | the stack's `worker_name` |
| `SshHost` | the host component of the row's `base_url` |
| `SshHostKeyFingerprint` | `[Seekr] ssh_host_key_fingerprint` in **that stack's** `config.ini`, sent at check-in |
| `CompletedPath` | the top level of `config.psd1`, inherited by every stack |
| everything else | the shared SSH settings, written once |

So the only thing to confirm on the PN box is that these are present at the top level of
`config.psd1` and that there are **no per-stack `Sources` blocks**:

```powershell
SeekrUrl            = 'http://100.64.10.10:8001'
SeekrApiKey         = 'the same key the stacks use'
SeekrTimeoutSeconds = 10
CompletedPath       = '/completed'
```

`Sources` still exists as an **optional per-stack override list**, and is normally absent.
It is not a switch and not a filter: an entry for a stack Seekr does not report produces no
source at all. Use it only when deriving `SshHost` from `base_url` is wrong — a stack whose
Soularr sits behind a reverse proxy, say.

The SSH user on the new host must be able to read **and delete** under `CompletedPath`.

**Verification.** Watch one Assemble:

```
enumerating stack1:/completed, stack2:/completed - target 500 track(s) / 60GB
```

Both sources named, and no `skipped N unreachable source(s)` line. Then confirm a batch
draws from both — the manifest's album entries carry a `Source` field.

`tools/pn-pipeline/README.md` is the reference for everything PN-side.

---

## Step 4 — Read the observability

This is a step, not a nicety. On the Seekr UI's **Downloader** page:

- the capacity headline reads **"N of N stacks up"**;
- the per-worker table lists every stack with its own state, heartbeat, claims and
  last-seen;
- the worker switcher offers **All stacks / \<stack1\> / \<stack2\> / …**, and selecting one
  scopes the panel, the control buttons and the log stream to that stack.

---

## First 24 hours: what to watch

| Watch | Where | What it means |
|---|---|---|
| Claim counts per worker | the per-worker table, or `SELECT worker, count(*) FROM album_claims GROUP BY worker` | A stack at zero while the other is busy is registered but not taking work. |
| `stale_workers` | the panel's "stack(s) have stopped taking work" strip | 30 minutes of silence from an **enabled** worker. Catches what a reachability check cannot: a stack whose API answers while its daemon stopped claiming. |
| `skipped N unreachable source(s)` | PN's Assemble log | A stack PN cannot read. The line names the source **and the reason**. This is the one fleet failure with no other symptom: batches still ship, just from half the stacks. |
| `Album (2)` WARNs | PN's Ship log | Two same-named releases reached the destination. The claim-time guard should have stopped that, so investigate rather than ignore — it is the backstop firing, not the design working. |
| `Expired N stale album claim(s)` | Seekr's log | Normal after a stack restarts ungracefully. The albums stay wanted; the reaper is deliberately incapable of un-wanting anything. |
| **Claims held vs work in hand** | the per-worker table's Claims column, against that stack's `/api/status` `admitted + pending + checked_out + importing` | These must track each other. A stack whose claim count sits near the ceiling while it works one or two albums is holding leases on albums nobody can reach — the failure that halved fleet throughput before it was found. `checked_out` is the one that is easy to miss: albums claimed and being searched are in neither `pending` nor `admitted`. |
| `Releasing N lease(s) on album(s) this stack is no longer working` | the stack's log | The heartbeat's backstop caught a release site that missed one. Self-healing, but it means a code path is not giving leases back on its own — worth chasing rather than tolerating. |

---

## Seekr-side settings that govern the fleet

All three are editable in the Settings UI.

| Setting | Default | What it does |
|---|---|---|
| `SEEKR_CHECKIN_HOST_ALLOWLIST` | empty (tailnet only) | Extra hosts or CIDRs a self-registering stack may advertise itself at, beyond `100.64.0.0/10`. Comma-separated. Needed only when stacks are reached by name — the test environment sets `soularr,soularr2` for exactly that reason. This bounds the **self-asserted** `base_url`; the operator PUT is deliberately unbounded. |
| `SEEKR_EXPIRE_STALE_CHECKINS` | on | Mark a stack DEPARTED after 30 minutes without a check-in (six missed). Nothing else expires a row, so without it a stack that died hard stays listed for ever and is never drained off the end of PN. A departure is not a deletion: the stack rejoins automatically when it registers again. |
| `SEEKR_ALERT_ON_WORKER_DOWN` | off | Alert when a registered, enabled stack has not claimed, renewed or released for 30 minutes. Needs `SEEKR_NTFY_URL` too. **Turn this on once you run more than one stack** — that is the case it exists for: a silently dead stack halves throughput while every panel reads healthy. |

---

## Taking a stack down

A **clean** stop is the whole procedure: Soularr releases its claims, drains in-flight
imports, and checks out of the fleet last — so "departed" also means "done writing to
`/completed`". PN then keeps gathering from the departed host until a **successful, empty**
enumeration proves there is nothing left, and only then stops contacting it.

```bash
docker compose stop        # or `down`; both are clean
```

Verified live: a clean stop took a worker from 44 live claims to none.

**If it did not stop cleanly** (SIGKILL, power cut, host crash), wait out
`CLAIM_TTL_SECONDS` (600 s) plus one reaper pass (60 s). Its claims then expire and the
albums return to the pool **still wanted**.

### Decommissioning the host as well

Only after PN has said it drained the stack.

1. Confirm PN retired it — the Assemble log says so by name. `drained` means a successful
   empty listing; `unconfirmed` means it could not be listed twice running and **may still
   hold albums**.
2. `DELETE /downloader/workers/<name>` to forget the row.
3. Only then withdraw the SSH keys or decommission the host.

> **Do not delete the row while the stack holds live claims.**
> `DELETE /downloader/workers/{name}` deliberately leaves claims alone, so you would be
> handing the albums to another stack while the forgotten one may still be downloading
> them — and you would no longer be able to see that it is.

### Taking a stack out of the pool without stopping it

`PUT {"enabled": false}`. Seekr stops sending it work and `stale_workers` stops reporting
it. It keeps downloading what it already holds, and **PN keeps gathering from it** — that
is deliberate: `enabled` is never a gather filter, and a disabled stack still holds
completed albums only PN can move.

### Recovering a retired host

If PN retired a departed stack as `unconfirmed` while it may still hold albums, the normal
recovery is to start the stack again — but the case that produced that retirement is a host
that would not answer. So `PUT /downloader/workers/{name}` **clears `departed_at`**, which
puts the host back on PN's drain list from Seekr's side. It is the only way to clear a
departure without starting the stack.

The one exception: a PUT with `enabled: false` does **not** clear it. Disabling is the
operator saying "take this stack out", which is the opposite of "configured and current" —
and clearing it there would resume SSH to a machine PN had finished with.

---

## Adding an overflow storage box to a stack

Order matters; each step is the precondition for the next. Details and the reasons are in
`README.md` → *Overflow offload*.

1. **Seekr first, then PN.** Seekr must acknowledge the box at check-in, and PN must know
   about tiers, before any stack moves an album there. **List the box in every PN
   pipeline's `OverflowBoxes`** (host, user and path exactly as `[Offload]` declares them)
   and restart the watcher. PN refuses any box not listed there, and albums moved to it
   would sit undrained. The watcher's `WARN` for a refused box gives the exact entry to
   add.
2. **Verify the box.** First run the helper's probe (`README.md` → *Setting up a storage
   box*, step 1): it must end `OFFLOAD_OK`, and `INFO effective free` must be the account's
   quota room, not the host's disk. Then run PN's `verify-claims.ps1`, using a scratch root on
   the SAME filesystem as the overflow path. Do not continue on a failure.
3. **Keys.** Put the stack's public key and every PN pipeline's public key in the box's
   `authorized_keys`. Mount the stack's private key and a checked `known_hosts` into the
   container.
4. **Configure `[Offload]` with `enabled = false`**, all connection keys set.
5. **Rebuild and restart the stack.** In the log, confirm there is **no**
   `offload is OFF:` line (the fingerprint cross-check, one-device check, Seekr's
   acknowledgement and the box probe all passed; the log shows
   `offload: box probe: effective free …`), and on the Seekr panel that the stack reports its offload
   state.
6. **Set `enabled = true`.** The next disk pause starts a pass; watch for
   `offload: moved <folder>` and the panel's `offloading x/yGB`.

---

## What NOT to do

- **Do not point two stacks at one Soulseek account.** They disconnect each other in a
  loop; it does not present as an error, it presents as both stacks being slow.
- **Do not share a `/completed`, a Soularr `/data`, or a beets library between stacks.**
  Each stack's verification beets is per-stack and ephemeral by design; sharing one
  re-introduces the cross-host beets lock this whole design exists to avoid.
- **Do not give two stacks the same `worker_name`.** They renew and release each other's
  claims, so each keeps losing albums it is still downloading. This is caught rather than
  silent: the second stack is refused with a 409 naming both installations and the fix,
  exits non-zero, and restart-loops with that ERROR on every loop. The refused stack
  changes nothing about the row it collided with.
- **DO NOT COPY A STACK'S `/data` (or its `soularr/` var dir) TO SEED A NEW ONE.** It
  clones `instance_id`, and two stacks presenting one instance id look to Seekr like
  **one stack that keeps moving**: the row's `base_url` flaps between them on every
  re-assert, no error is ever raised, and the fan-out reaches whichever checked in last.
  The collision rule cannot catch this — from Seekr's side it is indistinguishable from the
  legitimate address change that rule exists to permit. Copy `config.ini` and seed the rest
  fresh. If you already did it, delete the duplicate `instance_id` file and restart that
  stack; it generates its own.
- **Do not "clean up and start fresh" in a PN staging tree.** Pull deletes an album from
  its source `/completed` as soon as a local copy verifies, so `PnInputDir` may hold the
  only copy.
- **Do not widen the claim timeout** because of the burst of claim timeouts right after a
  Seekr restart. The call is 4 ms warm; that burst is cold page cache competing with the
  startup cache-warm, and the client already retries.
- **Do not re-raise PN throughput as a blocker.** Assessed and accepted: ~1,600 albums/day
  for the entire fleet. If you re-measure it, do not use a small batch — it is nearly all
  fixed cost and projects about 5× wrong.

---

## Checking a fleet's config before you start it

`test-environment/e2e-harness/check_fleet_config.py` is the static control for everything
above that fails silently: shared `worker_name`, shared `advertise_url`, a cloned
`instance_id`, a shared Soulseek account, two stacks driving one slskd, and the media
paths. It is host-side and needs no containers, because every failure it catches is cheap
before a stack starts and expensive after.

It reads the **`test-environment/` tree** and its stack list is a constant at the top of
the file. To run it against a production fleet, point `HERE` and `STACKS` at the hosts'
config directories — or copy the four `config.ini` files somewhere and run it over those.
Adding a stack to it is one line.

The `instance_id` check is the *only* control for a cloned `var_dir`, and it has to be
static: the runtime rule cannot see that failure at all.

---

## See also

- `README.md` — **Running more than one stack**, and the config reference for every key
  above.
- `tools/pn-pipeline/README.md` — **Gathering from several download stacks**: how PN
  derives its sources, drains a departed one, and behaves when Seekr is unreachable.
- `tools/pn-pipeline/DEPLOY.md` — standing the PN box itself up.
- `docs/superpowers/specs/2026-09-02-fleet-stack-self-registration-design.md` — the
  design, and §14 for the amendments that supersede §§3–11 above it.
