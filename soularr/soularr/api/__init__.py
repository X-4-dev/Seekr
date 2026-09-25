"""
Soularr API: a small Flask application that exposes metrics, logs, and daemon
control to Seekr over HTTP.

It is deliberately decoupled from the soularr runtime — it runs as its own
process (``python -m soularr.api``) alongside the scheduled run loop and only
reads files from disk (config.ini for log-path resolution, status.json, stats.db,
and the log file itself). Expose it only on a trusted network/tailnet.
"""
import os
import json
import time
import hmac
import signal
import configparser

from flask import Flask, Response, jsonify, request

from soularr import stats, control, beets_import, status

# Default log filename, kept in sync with soularr's setup_file_paths default.
DEFAULT_LOG_FILENAME = "soularr.log"
# Stats DB filename, kept in sync with soularr.config_loader.setup_file_paths
# (var_dir/stats.db).
STATS_DB_FILENAME = "stats.db"
# Daemon status filename, kept in sync with soularr.config_loader.setup_file_paths
# (var_dir/status.json).
STATUS_FILENAME = "status.json"
# Daemon control command file (Seekr integration Phase 2/3), kept in sync with
# soularr.config_loader.setup_file_paths (var_dir/control.json). The API server
# writes pause/resume/run commands here; the daemon reads them. See soularr/control.py.
CONTROL_FILENAME = "control.json"
# Single-instance lock file, kept in sync with setup_file_paths
# (var_dir/.soularr.lock). Carries the daemon's pid (diagnostic) used for the
# low-latency SIGUSR1 "run now" wake.
LOCK_FILENAME = ".soularr.lock"


def resolve_control_config(config_dir):
    """
    Resolve the inbound control secret and the open opt-in for the mutating control
    API, in the API server's own process (it doesn't run soularr's config_loader).

    Reads ``[API] api_key`` / ``allow_unauthenticated_control`` from config.ini,
    expanding env vars like soularr's EnvInterpolation, and falls back to the
    ``SOULARR_API_KEY`` env var for the key (so the secret can be env-only). Returns
    ``(api_key_or_None, allow_open_bool)``.
    """
    api_key = os.environ.get("SOULARR_API_KEY", "").strip() or None
    allow_open = False
    config_path = _get_config_path(config_dir)
    if os.path.exists(config_path):
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read(config_path)
            # Accept [API] api_key (new name) or [WebUI] api_key (old name from the
            # webui module this replaced) so existing configs don't silently lose auth.
            raw = os.path.expandvars(parser.get("API", "api_key", fallback="")).strip()
            if not raw:
                raw = os.path.expandvars(parser.get("WebUI", "api_key", fallback="")).strip()
            if raw:
                api_key = raw
            allow_open = parser.getboolean(
                "API", "allow_unauthenticated_control", fallback=False
            )
        except (configparser.Error, ValueError):
            pass
    return api_key, allow_open


def _pid_is_soularr(pid):
    """
    Confirm `pid` belongs to a live soularr process by inspecting /proc/<pid>/cmdline
    (Linux, where the daemon runs). Returns True only if the command line clearly
    identifies soularr; returns False on any doubt — a missing/unreadable cmdline, a
    different process, or a platform without /proc.

    This is the guard that makes signalling the lock-file pid safe. The pid in
    .soularr.lock is written diagnostically and is NOT cleared when the daemon dies
    in a container (the kernel advisory lock handles liveness, not the file), so the
    file can carry a STALE pid. If the OS has recycled that pid for an unrelated
    process, signalling it would deliver SIGUSR1 to a stranger — and SIGUSR1's
    default disposition TERMINATES a process that doesn't handle it. Verifying the
    target is actually soularr before signalling prevents killing a recycled-pid
    bystander; when in doubt we skip the signal and let the authoritative control
    file trigger the daemon on its next poll.
    """
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            # cmdline is NUL-separated argv; decode loosely and match our module name.
            cmdline = f.read().replace(b"\x00", b" ").decode("utf-8", "replace")
    except OSError:
        return False
    return "soularr" in cmdline.lower()


def _signal_daemon(var_dir):
    """
    Best-effort low-latency "run now" wake: send SIGUSR1 to the daemon pid recorded
    in the lock file so it collapses its idle poll sleep immediately. Returns True
    if a signal was delivered. The control-file command written alongside is the
    authoritative, portable trigger — this is purely a latency optimisation — so
    every failure path (no lock file, unreadable/stale pid, non-POSIX platform, dead
    process, or a pid that isn't soularr) is swallowed and the daemon still picks the
    command up within one poll.

    POSIX-only (SIGUSR1); a no-op returning False elsewhere. Never signals our own
    pid (the API server), which would be a same-process self-signal, not the daemon,
    and never signals a pid that doesn't verifiably belong to a soularr process (see
    _pid_is_soularr) — the lock file can hold a stale, recycled pid.
    """
    if not hasattr(signal, "SIGUSR1"):
        return False
    try:
        with open(os.path.join(var_dir, LOCK_FILENAME), encoding="utf-8") as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        return False
    if pid <= 0 or pid == os.getpid():
        return False
    if not _pid_is_soularr(pid):
        return False
    try:
        os.kill(pid, signal.SIGUSR1)
        return True
    except OSError:
        return False


def _get_config_path(config_dir):
    """Path to config.ini, preferring the configured dir, falling back to cwd."""
    candidate = os.path.join(config_dir, "config.ini")
    if os.path.exists(candidate):
        return candidate
    cwd_candidate = os.path.join(os.getcwd(), "config.ini")
    if os.path.exists(cwd_candidate):
        return cwd_candidate
    return candidate


def _resolve_log_path(config_dir, var_dir):
    """
    Resolve the log file the same way soularr.utils.resolve_log_path does, so the
    stream always tails the file the run actually writes: default
    ``<var_dir>/soularr.log``, overridden by an explicit [Logging] filename
    (absolute used as-is, relative resolved against var_dir).
    """
    default_path = os.path.join(var_dir, DEFAULT_LOG_FILENAME)
    config_path = _get_config_path(config_dir)
    if not os.path.exists(config_path):
        return default_path
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(config_path)
    except configparser.Error:
        return default_path
    filename = parser.get("Logging", "filename", fallback=None)
    if not filename:
        return default_path
    # Match soularr's EnvInterpolation, which expands env vars in every config
    # value — otherwise a filename like "${DATA}/soularr.log" would resolve
    # differently here than in the process that writes the log.
    filename = os.path.expandvars(filename)
    if os.path.isabs(filename):
        return filename
    return os.path.join(var_dir, filename)


def _resolve_needs_review_dir(config_dir):
    """
    Resolve ``[Import] needs_review_dir`` from config.ini in the API server's own
    process (it doesn't run soularr's config_loader), expanding env vars like
    soularr's EnvInterpolation so both processes resolve the same path. Returns
    None when the config or the key is missing/blank — the live review queue then
    reports configured=False.
    """
    config_path = _get_config_path(config_dir)
    if not os.path.exists(config_path):
        return None
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(config_path)
        raw = os.path.expandvars(
            parser.get("Import", "needs_review_dir", fallback="")).strip()
    except (configparser.Error, ValueError):
        return None
    return raw or None


def _open_log(log_path):
    """
    Open the log file in binary mode and capture its inode for rotation detection.

    Tolerates the file being momentarily absent (e.g. between an external rotation
    deleting the active file and the writer recreating it): waits for it to reappear
    rather than letting a FileNotFoundError escape and kill the stream generator.
    """
    while True:
        if not os.path.exists(log_path):
            time.sleep(0.5)
            continue
        try:
            f = open(log_path, "rb")
        except OSError:
            # Lost the race (deleted again between the existence check and the open),
            # or transiently unreadable. Wait and retry rather than letting the
            # exception escape and kill the stream generator.
            time.sleep(0.5)
            continue
        try:
            inode = os.fstat(f.fileno()).st_ino
        except OSError:
            inode = None
        return f, inode


def _tail_offset(f, n: int) -> int:
    """Return the byte offset of the start of the last `n` lines in binary file f."""
    f.seek(0, 2)
    size = f.tell()
    if size == 0:
        return 0
    remaining = size
    needed = n + 1  # scan for the (n+1)-th \n from end; start is one byte after it
    chunk = 4096
    while remaining > 0:
        read = min(chunk, remaining)
        remaining -= read
        f.seek(remaining)
        buf = f.read(read)
        count = buf.count(b"\n")
        if count >= needed:
            pos = len(buf)
            for _ in range(needed):
                pos = buf.rfind(b"\n", 0, pos)
            return remaining + pos + 1
        needed -= count
    return 0


# Seconds of silence after which _tail_log sends an SSE comment. Without it a
# quiet log (an idle or paused daemon) sends nothing for hours, and a
# disconnected client is noticed only on the next WRITE: this generator, and
# the thread proxying it in Seekr (a slot in its shared threadpool), stayed
# blocked until the next log line arrived.
_STREAM_KEEPALIVE_SECONDS = 15


def _tail_log(log_path, tail=None):
    """
    Generator yielding SSE 'data:' frames for each log line: replays the existing
    file then follows appended lines. When tail=N, only the last N lines are
    replayed; when tail=None the full file is replayed. Survives the file not
    existing yet (run hasn't started) and RotatingFileHandler rotations.
    """
    while not os.path.exists(log_path):
        yield ": waiting for log file\n\n"  # SSE comment frame keeps the connection alive
        time.sleep(2)

    f, inode = _open_log(log_path)
    try:
        if tail is not None:
            f.seek(_tail_offset(f, tail))
        for raw_line in f:
            yield f"data: {raw_line.decode('utf-8', 'replace').rstrip(chr(13) + chr(10))}\n\n"
        last_sent = time.monotonic()
        while True:
            raw_line = f.readline()
            if raw_line:
                yield f"data: {raw_line.decode('utf-8', 'replace').rstrip(chr(13) + chr(10))}\n\n"
                last_sent = time.monotonic()
                continue
            if time.monotonic() - last_sent >= _STREAM_KEEPALIVE_SECONDS:
                yield ": keepalive\n\n"  # SSE comment: EventSource ignores it
                last_sent = time.monotonic()
            # No new data. Detect a RotatingFileHandler rollover: the active file
            # is renamed out (soularr.log -> soularr.log.1) and a fresh one created
            # under the same name. Our fd still points at the renamed (old) inode,
            # so we must REOPEN by path — seeking the old fd would only re-stream
            # stale content and never see new lines. Detect it by inode change, or
            # by the on-disk file being shorter than our position (truncation /
            # filemode="w" restart).
            try:
                st = os.stat(log_path)
                rotated = (inode is not None and st.st_ino != inode) or st.st_size < f.tell()
            except OSError:
                # File deleted (e.g. external log rotation with create mode): treat
                # as rotated so we wait for the new file to appear and reopen it.
                rotated = True
            if rotated:
                f.close()
                f, inode = _open_log(log_path)
                continue
            time.sleep(0.5)
    finally:
        f.close()


def create_app(config_dir, var_dir, control_api_key=None, allow_open_control=False):
    """
    Build the Flask app bound to the given config/var directories.

    control_api_key / allow_open_control gate the MUTATING control endpoints
    (/api/run, /api/pause, /api/resume, /api/import) that Seekr drives. With a key
    set, those requests must carry a matching ``X-API-Key`` header; with no key set they are
    refused (403) unless allow_open_control opts in — so an unconfigured instance on
    a shared network can't be triggered by anyone. /api/stats and the log stream
    also require the key once one is configured; only /api/status stays open
    (Seekr polls it keyless, and it carries no sensitive data).
    """
    app = Flask(__name__, static_folder=None, template_folder=None)
    app.config["CONFIG_DIR"] = config_dir
    app.config["VAR_DIR"] = var_dir

    def _check_key(provided):
        """
        Constant-time API key comparison. Returns a Flask (response, status) rejection
        tuple on mismatch, else None. Only called when control_api_key is set.
        Compare as UTF-8 bytes: hmac.compare_digest raises TypeError on str operands
        containing non-ASCII characters, so an attacker sending a non-ASCII X-API-Key
        header would crash into a 500 instead of a clean 401.
        """
        if not hmac.compare_digest(
            provided.encode("utf-8"), control_api_key.encode("utf-8")
        ):
            return jsonify({"ok": False, "error": "invalid or missing API key"}), 401
        return None

    def _read_key_error():
        """
        Auth guard for the read-only endpoints that expose library detail
        (/api/stats, /stream, /api/queue): required when a key is configured, open
        when no key is configured (no key = no secret to enforce).

        /api/status is deliberately NOT in that list and stays open unconditionally:
        it carries only counts and a heartbeat, which is what makes it usable as a
        health probe by something that has no key to offer.
        """
        if not control_api_key:
            return None
        return _check_key(request.headers.get("X-API-Key", ""))

    def _control_key_error():
        """
        Auth guard for mutating control endpoints: required when a key is configured;
        when no key is configured, blocked by default unless allow_open_control opts in.
        """
        if control_api_key:
            return _check_key(request.headers.get("X-API-Key", ""))
        if allow_open_control:
            return None
        return jsonify({
            "ok": False,
            "error": "control API key not configured; mutating endpoints disabled",
        }), 403

    def _dispatch_control(command, signal_after=False):
        """Auth, then write the command to control.json (and optionally wake the daemon)."""
        rejection = _control_key_error()
        if rejection is not None:
            return rejection
        control_path = os.path.join(app.config["VAR_DIR"], CONTROL_FILENAME)
        if not control.write_control(control_path, command):
            return jsonify({"ok": False, "error": "failed to write control command"}), 500
        signalled = _signal_daemon(app.config["VAR_DIR"]) if signal_after else False
        return jsonify({"ok": True, "command": command, "signalled": signalled})

    @app.route("/stream")
    def stream():
        rejection = _read_key_error()
        if rejection is not None:
            return rejection
        tail_raw = request.args.get("tail")
        if tail_raw is not None:
            try:
                tail = int(tail_raw)
            except ValueError:
                return jsonify({"ok": False, "error": "tail must be a positive integer"}), 400
            if tail <= 0:
                return jsonify({"ok": False, "error": "tail must be a positive integer"}), 400
        else:
            tail = None
        log_path = _resolve_log_path(app.config["CONFIG_DIR"], app.config["VAR_DIR"])
        return Response(
            _tail_log(log_path, tail=tail),
            mimetype="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.route("/api/stats")
    def get_stats():
        rejection = _read_key_error()
        if rejection is not None:
            return rejection
        # The stats DB lives next to soularr's other state at var_dir/stats.db. It
        # may not exist (statistics disabled, or no run has finished yet);
        # stats_overview tolerates that by reporting exists=False with empty sections.
        db_path = os.path.join(app.config["VAR_DIR"], STATS_DB_FILENAME)
        # Wall-clock window for the aggregate panels; stats_overview normalises an
        # absent/invalid value back to the default, so no validation is needed here.
        window = request.args.get("window", stats.DEFAULT_WINDOW)
        # Depth of the recent lists, for a UI that pages through them. Clamped
        # (and defaulted) by stats.recent_limit, which likewise tolerates junk —
        # neither param may fail a stats fetch over what a caller typed.
        limit = stats.recent_limit(request.args.get("limit"))
        payload = stats.stats_overview(db_path, window=window, limit=limit)
        # Live review queue: the actual needs_review_dir contents, re-scanned per
        # request. Unlike the stats-history "review" section, an album the
        # operator has manually imported (removed from the folder) drops off.
        # Capped to the same depth: this one walks the folders it lists, so an
        # uncapped listing is the most expensive thing in the response.
        payload["review_dir"] = beets_import.review_queue_snapshot(
            _resolve_needs_review_dir(app.config["CONFIG_DIR"]), limit=limit
        )
        return jsonify(payload)

    @app.route("/api/status")
    def get_status():
        # The daemon writes status.json next to soularr's other state at
        # var_dir/status.json. It is absent in run-once mode (which never writes it);
        # report exists=False so callers can distinguish "no daemon" from a real error.
        # A half-written/corrupt file (read mid-rewrite, though the writer replaces
        # atomically) is treated the same as absent.
        path = os.path.join(app.config["VAR_DIR"], STATUS_FILENAME)
        if not os.path.exists(path):
            return jsonify({"exists": False})
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return jsonify({"exists": False})
        data["exists"] = True
        return jsonify(data)

    @app.route("/api/queue")
    def get_queue():
        # Key-gated like /api/stats, NOT open like /api/status. The original
        # version of this endpoint was open on the reasoning that it carries
        # "only the album ids Seekr handed us" — but it also carries artist and
        # album titles, which is the same class of data /api/stats is gated to
        # protect. An operator who configures a key has said they want the
        # read-only endpoints closed, and this one leaking what they are
        # downloading would quietly defeat that. With no key configured
        # _read_key_error returns None and this stays open, so nothing breaks
        # for deployments that never set one.
        rejection = _read_key_error()
        if rejection is not None:
            return rejection
        # The daemon writes queue.json next to status.json at var_dir. Absent
        # (run-once mode, or no poll cycle yet) reports exists=False, matching
        # /api/status, so a caller can tell "no daemon" from a real error. A
        # half-written/corrupt read is treated the same as absent.
        path = os.path.join(app.config["VAR_DIR"], status.QUEUE_FILENAME)
        if not os.path.exists(path):
            return jsonify({"exists": False})
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return jsonify({"exists": False})
        data["exists"] = True
        return jsonify(data)

    # --- Mutating control endpoints (Seekr integration Phase 3) -----------------
    # Drive the daemon's Phase 2 pause/resume/run primitives over HTTP by writing
    # control.json (read by the daemon loop + windowed monitor). Auth-gated;
    # /api/status and /api/queue above stay open for Seekr to poll keyless.
    @app.route("/api/run", methods=["POST"])
    def run_now():
        # "run now": write the command AND send SIGUSR1 to collapse the daemon's
        # idle sleep for a prompt cycle (signal is best-effort; the file triggers it
        # within one poll regardless).
        return _dispatch_control("run", signal_after=True)

    @app.route("/api/pause", methods=["POST"])
    def pause():
        # Suspend admission of new albums; in-flight downloads finish. Picked up at
        # the next cycle top / windowed poll (no wake signal needed).
        return _dispatch_control("pause")

    @app.route("/api/stop", methods=["POST"])
    def stop():
        # A pause that first cancels what is in flight: in-progress downloads are
        # cancelled in slskd with their partial files, and their claims released.
        # Imports beets has already started finish. Picked up within one windowed
        # poll, like pause.
        return _dispatch_control("stop")

    @app.route("/api/resume", methods=["POST"])
    def resume():
        return _dispatch_control("resume")

    @app.route("/api/import", methods=["POST"])
    def force_import():
        # Queue a force import: stop admitting albums, let in-flight transfers
        # finish, then run beets over everything downloaded but not imported. No
        # signal_after — the windowed poll picks the command up within 5s, and
        # apply_control sets wake_event itself for the discrete-mode idle sleep.
        # Single-flight is enforced daemon-side (tasks.request_force_import), so
        # a repeated POST is a no-op rather than a second pass.
        return _dispatch_control("import")

    return app
