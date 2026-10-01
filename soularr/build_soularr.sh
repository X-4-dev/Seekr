#!/bin/bash

# SOULARR_VERSION is what /api/status and Seekr's panel report for this image.
# The beets plugins live in the seekr repo's tools/beets-plugs/ (see Dockerfile).
docker build  --pull --no-cache --build-context beets-plugs=../tools/beets-plugs --build-arg SOULARR_VERSION="$(git describe --always --dirty 2>/dev/null || echo unknown)" -t registry.example/soularr:latest .

docker push registry.example/soularr:latest