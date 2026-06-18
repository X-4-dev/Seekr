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

ENTRYPOINT ["tini", "-g", "--"]
CMD ["/app/run.sh"]
