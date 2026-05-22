#!/bin/bash

docker build  --pull --no-cache -t registry.example/seekr:latest .

docker push registry.example/seekr:latest
