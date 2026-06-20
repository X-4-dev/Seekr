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
import tempfile
import configparser

from flask import Flask, Response, jsonify, render_template, request

from soularr import stats

# Default log filename, kept in sync with soularr's setup_file_paths default.
DEFAULT_LOG_FILENAME = "soularr.log"
# Stats DB filename, kept in sync with soularr.config_loader.setup_file_paths
# (var_dir/stats.db).
STATS_DB_FILENAME = "stats.db"
# Daemon status filename, kept in sync with soularr.config_loader.setup_file_paths
# (var_dir/status.json).
STATUS_FILENAME = "status.json"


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


def create_app(config_dir, var_dir):
    """Build the Flask app bound to the given config/var directories."""
    app = Flask(__name__)
    app.config["CONFIG_DIR"] = config_dir
    app.config["VAR_DIR"] = var_dir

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

    return app
