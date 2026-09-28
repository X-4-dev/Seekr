# TEST FIXTURE ONLY -- never deployed. A shell-capable SFTP storage box standing
# in for the real one while driving Soularr's overflow offload. The real box runs
# nothing but sshd: no Docker, no daemon (docs/superpowers/specs/
# 2026-09-27-overflow-box-quota-probe-design.md, Q1). atmoz/sftp is SFTP-only and
# cannot run `bash -s`, which the offload helper needs, so this is a plain Debian
# sshd with one non-root login, like the real box. python3: the helper reads the
# box's disk quota with it (this container's filesystem has none, so the probe
# reports "quota none").
FROM debian:trixie-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends openssh-server python3 \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /run/sshd \
    && useradd -m -s /bin/bash box \
    && mkdir -p /home/box/.ssh /home/box/data \
    && chown -R box:box /home/box \
    && chmod 700 /home/box/.ssh
COPY entrypoint.sh /entrypoint.sh
CMD ["/bin/sh", "/entrypoint.sh"]
