#!/bin/bash

cd ..

docker build  --pull --no-cache -f collection-agent/Dockerfile -t seekr-collection-agent:latest .
