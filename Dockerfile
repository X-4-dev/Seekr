FROM python:3.14-slim

WORKDIR /app

# Dependencies first so source changes don't invalidate the install layers.
COPY requirements.txt .

RUN apt-get update \
    && apt-get install -y --no-install-recommends tini \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir -r requirements.txt

COPY soularr/ ./soularr/
COPY run.sh ./

RUN sed -i 's/\r$//' run.sh \
    && chmod +x run.sh

# WebUI (log viewer + config editor). Served by soularr.webui when WEBUI_ENABLED
# is true (the default); templates/static ship inside the soularr/ package above.
EXPOSE 8265

ENV PYTHONUNBUFFERED=1
ENV IN_DOCKER=Yes
# Cap glibc per-thread malloc arenas: the import/search threads otherwise
# multiply arenas and the freed-but-retained heap inflates container RSS.
ENV MALLOC_ARENA_MAX=2

# Optional daemon health check (Phase 4.3). In daemon mode Soularr writes
# /data/status.json with a `heartbeat` epoch each poll; this marks the container
# unhealthy if the heartbeat goes stale. Commented out by default because a
# run-once (non-daemon) container never writes status.json and would always read
# as unhealthy. Uncomment when running with DAEMON_MODE=true, and set the staleness
# threshold to ~2x your daemon_poll_interval (default 300s -> 600s here).
# HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --retries=3 \
#   CMD python -c "import json,time,sys; d=json.load(open('/data/status.json')); sys.exit(0 if time.time()-d.get('heartbeat',0) < 600 else 1)"

ENTRYPOINT ["tini", "-g", "--"]
CMD ["/app/run.sh"]
