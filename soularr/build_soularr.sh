#!/bin/bash

# SOULARR_VERSION is what /api/status and Seekr's panel report for this image.
docker build  --pull --no-cache --build-arg SOULARR_VERSION="$(git describe --always --dirty 2>/dev/null || echo unknown)" -t registry.example/soularr:latest .

docker push registry.example/soularr:latest