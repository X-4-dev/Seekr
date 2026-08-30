#!/bin/bash
#
# Build and push the rotator manager. The deployment host pulls this image and
# does NOT build it, so a change under manager/ reaches production only after
# this script has run -- `docker compose build` no longer produces it.
#
# rotator-init runs the same image with --bootstrap, so both services move
# together and cannot drift.

docker build  --pull --no-cache -t registry.example/ip-rotator-manager:latest ./manager

docker push registry.example/ip-rotator-manager:latest
