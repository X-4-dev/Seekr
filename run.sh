#!/bin/bash

#This script is used when running the app through docker. It handles scheduling the script.

#Default interval is 300 seconds (5 minutes) if not set

INTERVAL=${SCRIPT_INTERVAL:-300}

while true; do
    #Pass in the arguments given to the bash script over to the Python script.
    #Runs in the foreground, so only one instance can ever be active at a time.
    #soularr is now a package, launched as a module so its submodules resolve.
    python -u -m soularr "$@"

    dt=$(date '+%d/%m/%Y %H:%M:%S');
    echo "$dt - Waiting for $INTERVAL seconds before checking again..."
    sleep $INTERVAL
done
