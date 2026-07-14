#!/bin/sh
# Entrypoint for the collection-host container: launch the byte-serving agent.
# The bundled `seekr` CLI is invoked separately via `docker exec` (it's a
# one-shot, not the long-lived process).
set -e

: "${SEEKR_AGENT_HOST:=0.0.0.0}"
: "${SEEKR_AGENT_PORT:=8266}"

# Fail closed: the agent serves collection bytes, so it must not come up without
# the shared key unless the operator has explicitly opted into an open posture
# (e.g. a fully trusted tailnet). Mirrors the request-time check in the agent.
if [ -z "${SEEKR_COLLECTION_KEY}" ] && [ "${SEEKR_COLLECTION_ALLOW_OPEN}" != "1" ]; then
    echo "collection-agent: refusing to start without SEEKR_COLLECTION_KEY" \
         "(set SEEKR_COLLECTION_ALLOW_OPEN=1 to run open on a trusted tailnet)" >&2
    exit 1
fi

if [ ! -d "${SEEKR_COLLECTION_ROOT:-/music}" ]; then
    echo "collection-agent: warning: SEEKR_COLLECTION_ROOT" \
         "(${SEEKR_COLLECTION_ROOT:-/music}) is not a directory —" \
         "is the music volume mounted?" >&2
fi

exec uvicorn collection_agent:app \
    --host "$SEEKR_AGENT_HOST" --port "$SEEKR_AGENT_PORT" --workers 1
