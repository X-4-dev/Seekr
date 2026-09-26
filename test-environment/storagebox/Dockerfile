# A shell-capable SFTP storage box for driving Soularr's overflow offload
# (docs/superpowers/specs/2026-09-26-soularr-overflow-offload-design.md).
# atmoz/sftp is SFTP-only and cannot run `bash -s`, which the offload helper
# needs, so this is a plain Debian sshd with one non-root login, like the real box.
FROM debian:trixie-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends openssh-server \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /run/sshd \
    && useradd -m -s /bin/bash box \
    && mkdir -p /home/box/.ssh /home/box/overflow \
    && chown -R box:box /home/box \
    && chmod 700 /home/box/.ssh
COPY entrypoint.sh /entrypoint.sh
CMD ["/bin/sh", "/entrypoint.sh"]
