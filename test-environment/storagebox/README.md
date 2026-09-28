# Storage box for the overflow-offload drive

**Test fixture only — never deployed.** A Debian sshd with one non-root login (`box`),
standing in for a real SFTP storage box. The real box runs nothing but sshd: no Docker, no
daemon (docs/superpowers/specs/2026-09-27-overflow-box-quota-probe-design.md). `atmoz/sftp` will
not do: it is SFTP-only and cannot run `bash -s`, which the offload helper needs.

The image includes python3 because the helper reads the box's disk quota with it. The
compose file runs the container with `seccomp:unconfined`, because Docker's default profile
refuses `quotactl_fd` with `EPERM` and the helper would then refuse the box. The volume has no
quota, so the probe reports `quota … none`.

## Recipe

From `test-environment/`:

1. **Keys** (git-ignored, under `soularr/offload/`):

   ```bash
   mkdir -p soularr/offload/keys
   ssh-keygen -q -t ed25519 -N "" -f soularr/offload/id_ed25519
   cp soularr/offload/id_ed25519.pub soularr/offload/keys/stack.pub
   # For PN's verify-claims run, add PN's public key as keys/pn.pub too.
   ```

2. **Build and start the box**, then put the stack's key and the box's host key into the
   `offload-keys` volume. OpenSSH refuses a world-readable private key, and a Windows bind
   mount cannot be anything else, which is why the key goes into a named volume:

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.offload.yml build storagebox soularr seekr
   docker compose -f docker-compose.yml -f docker-compose.offload.yml up -d storagebox
   MSYS_NO_PATHCONV=1 docker run --rm --network profile-net \
     -v seekr-profile_offload-keys:/k -v "$(pwd -W)/soularr/offload:/src:ro" \
     seekr-soularr:latest sh -c 'cp /src/id_ed25519 /k/ &&
       ssh-keyscan storagebox | grep -v "^#" > /k/known_hosts &&
       chown -R 1000:1000 /k && chmod 600 /k/id_ed25519 && ssh-keygen -lf /k/known_hosts'
   ```

   Scan EVERY key type (no `-t`): rclone's Go ssh negotiates its own preferred host-key
   type, and a `known_hosts` holding only ed25519 fails with `knownhosts: key mismatch`.
   The last command prints one line per key; take the ED25519 one's digest (after
   `SHA256:`). The WinSCP form for `host_key_fingerprint` is `ssh-ed25519 255 <digest>`,
   which is what `pn-pipeline.ps1 scan-hostkey` prints. WinSCP rejects a `SHA256:`
   prefix; PN strips one from an overflow declaration, but paste the plain form.

3. **Configure stack 1** (`soularr/config.ini`, do not commit): an `[Offload]` section with
   `sftp_host = storagebox`, `sftp_user = box`,
   `sftp_key_file = /offload-keys/id_ed25519`,
   `known_hosts_file = /offload-keys/known_hosts`, the fingerprint above,
   `path = /home/box/data/overflow`, and `enabled = true`. To force a pause without filling a
   disk, set `disk_headroom_gb` and `disk_resume_gb` far above the real free space; each
   pass then moves up to `max_gb_per_pass`.

4. **Start the stack**: `docker compose -f docker-compose.yml -f docker-compose.offload.yml
   up -d seekr slskd soularr`. Watch `docker logs -f soularr | grep offload`.

Inspect the box with `docker exec storagebox ls -la /home/box/data/overflow`. `/home/box/data`
is the `offload-box` named volume (one level above the overflow root, so PN's
`verify-claims.ps1` can use `/home/box/data/overflow-claimtest` on the same filesystem), so its contents survive a container rebuild; remove the
volume to start clean.
