#!/bin/bash

#This script is the docker entrypoint. It starts the API server and then runs soularr
#either as a long-lived daemon (DAEMON_MODE) or in the legacy run-once + sleep loop.

#Default interval is 300 seconds (5 minutes) if not set
INTERVAL=${SCRIPT_INTERVAL:-300}

#Record the container's OWN arguments where the `docker exec` tools can find them.
#Everything below forwards "$@" to the Python it launches, but import-missing and
#force-import forward only what the OPERATOR typed and otherwise fall back to a
#hardcoded /data -- so they matched the daemon only while this container was started
#with no arguments. Start it with `--config-dir /config` and the reviewer reads the
#wrong config.ini without complaint (either path loads) while force-import writes a
#control command the daemon never reads and still reports success.
#NUL-separated so a path containing spaces survives; read by
#config_loader.read_daemon_argv, whose soularr.DAEMON_ARGV_PATH must match this path.
#/tmp, not /run: the shipped compose runs this container as a non-root user.
printf '%s\0' "$@" > /tmp/soularr.argv 2>/dev/null || true

#Seed the beets config (optional import backend) into the mounted BEETSDIR on first
#boot so it persists on /data and stays operator-editable without rebuilding the
#image. Only copies when the destination config is absent — never clobbers edits.
#Harmless when use_beets is off (beets just isn't invoked).
BEETS_DIR="${BEETSDIR:-/data/beets}"
if [ ! -f "$BEETS_DIR/config.yaml" ] && [ -f /app/beets/config.yaml ]; then
    mkdir -p "$BEETS_DIR"
    cp /app/beets/config.yaml "$BEETS_DIR/config.yaml"
    #The baked-in config ships an empty discogs user_token (never commit a secret);
    #inject the real one from the env here so the seeded, persisted config is
    #authenticated. Only on this first-boot seed — later operator edits are preserved.
    if [ -n "$DISCOGS_TOKEN" ]; then
        sed -i "s|^\( *user_token:\).*|\1 $DISCOGS_TOKEN|" "$BEETS_DIR/config.yaml"
    fi
    echo "Seeded beets config into $BEETS_DIR/config.yaml"
fi

#Start the API server once in the background (metrics + control for Seekr on :8265).
#It is a separate long-lived process that outlives each per-cycle soularr run.
#Disable by setting API_ENABLED=false. tini -g forwards signals to the whole
#process group, so this is reaped on container stop. "$@" forwards the same
#--config-dir/--var-dir the main process gets.
#
#SUPERVISED: if the API exits for any reason it is restarted. Nothing else
#watches it — the daemon below is exec'd as PID 1, so a dead sidecar simply stays
#dead for the life of the container and Seekr's /downloader/status can only
#report "unreachable", which is indistinguishable from Soularr itself being down.
#That used to be masked: the daemon exited when slskd was unreachable, restarting
#the whole container and the sidecar with it. The daemon now waits instead, so
#the sidecar needs supervision of its own.
case "$(echo "${API_ENABLED:-true}" | tr '[:upper:]' '[:lower:]')" in
    1|true|yes|on)
        (
            #tini -g signals the whole process group, so a stop reaches both this
            #subshell and its current child. The trap runs once that child has
            #returned, which is what stops the loop restarting it on the way out.
            trap 'exit 0' TERM INT
            #...and that same group delivery is why USR1/USR2 must be IGNORED here.
            #SIGUSR1 is the documented low-latency "run now" wake for the DAEMON
            #(`docker kill -s USR1 <container>`, api._signal_daemon), but tini -g
            #delivers it to every process in the group -- including this supervisor
            #and its child. Neither handles USR1, so the default disposition
            #terminated BOTH: the subshell died with the server, so nothing logged
            #"soularr.api exited" and nothing ever restarted it. One documented
            #run-now silently removed the API Seekr polls for the life of the
            #container, leaving /downloader/status reporting "unreachable" -- the
            #exact failure the supervision above exists to prevent.
            #MEASURED 2026-09-01: :8266 answered 200, `docker kill -s USR1` -> 000,
            #with zero "exited" lines in the log.
            #IGNORE rather than trap, deliberately: a signal set to ignore is
            #inherited across exec, so `python -u -m soularr.api` below is immune
            #too. A handler would be reset to the default in the child, which would
            #keep dying (just noisily, and with a 5s outage each time).
            #USR2 for the same reason: nothing uses it, so it would kill the sidecar
            #exactly as silently the first time anyone sent one.
            #The daemon is unaffected -- this trap is scoped to this subshell, and
            #the daemon installs a real USR1 handler of its own regardless.
            trap '' USR1 USR2
            while true; do
                python -u -m soularr.api "$@"
                status=$?
                #A clean exit is still unexpected for a long-lived server, so that
                #is restarted too. Never faster than every 5s: a sidecar that
                #cannot start at all (bad config, port already bound) must back
                #off rather than spin.
                echo "soularr.api exited ($status); restarting in 5s"
                sleep 5
            done
        ) &
        ;;
esac

#DAEMON_MODE (Phase 3): run one long-lived process that loads caches once and
#continuously streams the wanted list, waiting for slskd to be healthy at startup
#and shutting down gracefully on container stop. tini -g forwards SIGTERM to the
#process, which finishes in-flight imports and leaves downloads in slskd to resume
#on the next start (rely on the container restart policy to bring it back up).
#This replaces the external sleep loop, so there is no SCRIPT_INTERVAL relaunch.
case "$(echo "${DAEMON_MODE:-false}" | tr '[:upper:]' '[:lower:]')" in
    1|true|yes|on)
        #soularr is a package, launched as a module so its submodules resolve.
        exec python -u -m soularr --daemon "$@"
        ;;
esac

#Legacy run-once + sleep loop (cron-style): a fresh process every SCRIPT_INTERVAL.
while true; do
    #Pass in the arguments given to the bash script over to the Python script.
    #Runs in the foreground, so only one instance can ever be active at a time.
    python -u -m soularr "$@"

    dt=$(date '+%d/%m/%Y %H:%M:%S');
    echo "$dt - Waiting for $INTERVAL seconds before checking again..."
    sleep $INTERVAL
done
