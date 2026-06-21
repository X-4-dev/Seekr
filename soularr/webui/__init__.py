"""
Soularr WebUI: a small Flask application that lets you watch the live log and
edit config.ini from a browser, without shelling into the container.

It is deliberately decoupled from the soularr runtime — it runs as its own
process (``python -m soularr.webui``) alongside the scheduled run loop and only
touches two files on disk: ``config.ini`` (read/write) and the persistent log
file (read/tail). It does not trigger runs and has no authentication, so expose
it only on a trusted network.
"""
import os
import json
import time
import hmac
import signal
import tempfile
import configparser

from flask import Flask, Response, jsonify, render_template, request

from soularr import stats, control

# Default log filename, kept in sync with soularr's setup_file_paths default.
DEFAULT_LOG_FILENAME = "soularr.log"
# Stats DB filename, kept in sync with soularr.config_loader.setup_file_paths
# (var_dir/stats.db).
STATS_DB_FILENAME = "stats.db"
# Daemon status filename, kept in sync with soularr.config_loader.setup_file_paths
# (var_dir/status.json).
STATUS_FILENAME = "status.json"
# Daemon control command file (Seekr integration Phase 2/3), kept in sync with
# soularr.config_loader.setup_file_paths (var_dir/control.json). The WebUI writes
# pause/resume/run commands here; the daemon reads them. See soularr/control.py.
CONTROL_FILENAME = "control.json"
# Single-instance lock file, kept in sync with setup_file_paths
# (var_dir/.soularr.lock). Carries the daemon's pid (diagnostic) used for the
# low-latency SIGUSR1 "run now" wake.
LOCK_FILENAME = ".soularr.lock"


def resolve_control_config(config_dir):
    """
    Resolve the inbound control secret and the open opt-in for the mutating control
    API, in the WebUI's own process (it doesn't run soularr's config_loader).

    Reads ``[WebUI] api_key`` / ``allow_unauthenticated_control`` from config.ini,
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
            raw = os.path.expandvars(parser.get("WebUI", "api_key", fallback="")).strip()
            if raw:
                api_key = raw
            allow_open = parser.getboolean(
                "WebUI", "allow_unauthenticated_control", fallback=False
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
    pid (the WebUI), which would be a same-process self-signal, not the daemon, and
    never signals a pid that doesn't verifiably belong to a soularr process (see
    _pid_is_soularr) — the lock file can hold a stale, recycled pid.
    """
    if not hasattr(signal, "SIGUSR1"):
        return False
    try:
        with open(os.path.join(var_dir, LOCK_FILENAME)) as f:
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
    viewer always tails the file the run actually writes: default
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


def _open_log(log_path):
    """Open the log file and capture its inode for rotation detection."""
    f = open(log_path, "r", encoding="utf-8", errors="replace")
    try:
        inode = os.fstat(f.fileno()).st_ino
    except OSError:
        inode = None
    return f, inode


def _tail_log(log_path):
    """
    Generator yielding SSE 'data:' frames for each log line: replays the existing
    file then follows appended lines. Survives the file not existing yet (run
    hasn't started) and RotatingFileHandler rotations.
    """
    # Wait for the file to appear (a fresh data dir won't have it until the first
    # run logs something).
    while not os.path.exists(log_path):
        yield ": waiting for log file\n\n"  # SSE comment frame keeps the connection alive
        time.sleep(2)

    f, inode = _open_log(log_path)
    try:
        # Replay everything written so far, then follow.
        for line in f:
            yield f"data: {line.rstrip(chr(10))}\n\n"
        while True:
            line = f.readline()
            if line:
                yield f"data: {line.rstrip(chr(10))}\n\n"
                continue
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
                rotated = False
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
    (/api/run, /api/pause, /api/resume) that Seekr drives. With a key set, those
    requests must carry a matching ``X-API-Key`` header; with no key set they are
    refused (403) unless allow_open_control opts in — so an unconfigured instance on
    a shared network can't be triggered by anyone. The read-only endpoints
    (/api/status, /api/stats, /api/config, log stream) stay open as before.
    """
    app = Flask(__name__)
    app.config["CONFIG_DIR"] = config_dir
    app.config["VAR_DIR"] = var_dir

    def _control_key_error():
        """
        Return a Flask (response, status) tuple if the request must be rejected for
        the mutating control endpoints, else None to proceed. Uses a constant-time
        comparison so the key can't be recovered by timing.
        """
        if control_api_key:
            provided = request.headers.get("X-API-Key", "")
            # Compare as UTF-8 bytes, not str: hmac.compare_digest raises TypeError
            # on str operands containing non-ASCII characters, so an attacker (or a
            # misconfigured client) sending a non-ASCII X-API-Key header would crash
            # the comparison into a 500 instead of a clean 401. Encoding both sides
            # keeps the comparison constant-time and total over any header value.
            if not hmac.compare_digest(
                provided.encode("utf-8"), control_api_key.encode("utf-8")
            ):
                return jsonify({"ok": False, "error": "invalid or missing API key"}), 401
            return None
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

    @app.route("/")
    def index():
        return render_template("index.html")

    @app.route("/api/config", methods=["GET"])
    def get_config():
        path = _get_config_path(app.config["CONFIG_DIR"])
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                content = f.read()
            exists = True
        else:
            content = ""
            exists = False
        return jsonify({"content": content, "path": path, "exists": exists})

    @app.route("/api/config", methods=["POST"])
    def save_config():
        data = request.get_json(silent=True) or {}
        content = data.get("content")
        if content is None:
            return jsonify({"ok": False, "error": "no content"}), 400
        path = _get_config_path(app.config["CONFIG_DIR"])
        try:
            # Atomic write: a concurrent run that starts mid-save reads either the
            # old or the new file in full, never a half-written one.
            target_dir = os.path.dirname(path) or "."
            os.makedirs(target_dir, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=target_dir, suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(content)
                os.replace(tmp, path)
            except BaseException:
                if os.path.exists(tmp):
                    os.remove(tmp)
                raise
        except OSError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 500
        return jsonify({"ok": True, "path": path})

    @app.route("/stream")
    def stream():
        log_path = _resolve_log_path(app.config["CONFIG_DIR"], app.config["VAR_DIR"])
        return Response(
            _tail_log(log_path),
            mimetype="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.route("/api/stats")
    def get_stats():
        # The stats DB lives next to soularr's other state at var_dir/stats.db. It
        # may not exist (statistics disabled, or no run has finished yet);
        # stats_overview tolerates that by reporting exists=False with empty
        # sections, so the UI shows a friendly hint instead of a wall of zeros.
        # It serves every panel from one connection rather than one per query.
        db_path = os.path.join(app.config["VAR_DIR"], STATS_DB_FILENAME)
        return jsonify(stats.stats_overview(db_path))

    @app.route("/api/status")
    def get_status():
        # The daemon writes status.json next to soularr's other state at
        # var_dir/status.json. It is absent when statistics... err, when no daemon
        # has run (run-once mode never writes it), so report exists=False so the UI
        # shows a friendly hint rather than erroring. A half-written/corrupt file
        # (read mid-rewrite, though the writer replaces atomically) is treated the
        # same as absent.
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

    # --- Mutating control endpoints (Seekr integration Phase 3) -----------------
    # Drive the daemon's Phase 2 pause/resume/run primitives over HTTP by writing
    # control.json (read by the daemon loop + windowed monitor). Auth-gated; the
    # read-only /api/status above stays open for Seekr to poll.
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

    @app.route("/api/resume", methods=["POST"])
    def resume():
        return _dispatch_control("resume")

    return app
