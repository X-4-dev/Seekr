# A booted Debian 12 (the music server's release) with systemd as PID 1, for
# scope-run.sh: the memory-cap scope needs a real systemd to talk to.
FROM python:3.14-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends systemd systemd-sysv dbus procps \
    && rm -rf /var/lib/apt/lists/*
STOPSIGNAL SIGRTMIN+3
CMD ["/lib/systemd/systemd"]
