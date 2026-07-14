#!/bin/bash

cd ..

docker build  --pull --no-cache -f collection-agent/Dockerfile -t registry.example/seekr-collection-agent:latest .

docker push registry.example/seekr-collection-agent:latest