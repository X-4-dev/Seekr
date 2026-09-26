# Storage box for the overflow-offload drive

A Debian sshd with one non-root login (`box`), standing in for a real SFTP storage box
(docs/superpowers/specs/2026-09-26-soularr-overflow-offload-design.md). `atmoz/sftp`
will not do: it is SFTP-only and cannot run `bash -s`, which the offload helper needs.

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
       ssh-keyscan -t ed25519 storagebox > /k/known_hosts &&
       chown -R 1000:1000 /k && chmod 600 /k/id_ed25519 && ssh-keygen -lf /k/known_hosts'
   ```

   The last command prints `256 SHA256:<digest>`; the WinSCP form for
   `host_key_fingerprint` is `ssh-ed25519 255 SHA256:<digest>`.

3. **Configure stack 1** (`soularr/config.ini`, do not commit): an `[Offload]` section with
   `sftp_host = storagebox`, `sftp_user = box`,
   `sftp_key_file = /offload-keys/id_ed25519`,
   `known_hosts_file = /offload-keys/known_hosts`, the fingerprint above,
   `path = /home/box/overflow`, and `enabled = true`. To force a pause without filling a
   disk, set `disk_headroom_gb` and `disk_resume_gb` far above the real free space; each
   pass then moves up to `max_gb_per_pass`.

4. **Start the stack**: `docker compose -f docker-compose.yml -f docker-compose.offload.yml
   up -d seekr slskd soularr`. Watch `docker logs -f soularr | grep offload`.

Inspect the box with `docker exec storagebox ls -la /home/box/overflow`. The overflow root
is the `offload-box` named volume, so its contents survive a container rebuild; remove the
volume to start clean.
