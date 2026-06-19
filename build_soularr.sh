#!/bin/bash

docker build  --pull --no-cache -t registry.example/soularr:latest .

docker push registry.example/soularr:latest