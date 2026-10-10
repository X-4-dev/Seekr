"""beettiming: record where a `beet import` spends its wall-clock time.

Diagnostics, plus one guard: every `requests` call that has no timeout (or a None
part, as python3-discogs-client's `(None, None)`) gets `http_timeout`, default
(10, 30) seconds. Without that, a TLS handshake that stalls blocks the metadata
lookup and so the whole import, forever (docs/handoff-beets-hang.md). A timed-out
source returns no candidates for that album; the import goes on. Otherwise it
changes no matching, tagging or file behaviour. It writes one
JSON line per timed span to `beettiming.path` (default
`<beets config dir>/beettiming.jsonl`); `beettiming_report.py`, beside this file,
reads that back.

Drop this file into any install's `pluginpath` and add `beettiming` to `plugins:`.
It is written for beets 2.12.0 and verified on 2.14.1 (tests/test_beettiming.py
drives a real import on whichever is installed). A future beets that renames a
hook loses that one kind of span; it must never fail an import.

What is timed, and why it has to be read with the pipeline in mind:

  kind "task"      one importer stage for one album: `lookup` (candidate search),
                   `choose` (includes time a human spends at an interactive
                   prompt), `duplicate_check`, `library_add`, `files` (move + write
                   + the `import_task_files` listeners, e.g. scrub) and `finalize`.
  kind "stage"     a plugin's own import stage (lyrics, fetchart, lastgenre...).
  kind "listener"  one plugin's handler for one event (scrub on import_task_files...).
  kind "source"    one metadata source's `candidates` etc. for one album. beets (2.12,
                   2.14) runs the sources CONCURRENTLY, so an album's lookup takes as long
                   as its slowest source, not the sum of them. They run on executor
                   threads; each span still names its album because the submitting
                   thread's album travels with the work (`_install_executor`), so
                   several albums can be looked up at once without mislabelling.
  kind "item"      `move` / `write` of one file (parent says who asked: the
                   importer's `files` stage or a listener such as scrub).
  kind "http"      one requests call, outermost only: `ms` includes any client-side
                   rate-limit sleep; `wire_ms` is time inside the transport adapter
                   (urllib3's own retries included). `rl` holds the response's
                   rate-limit headers (Discogs' remaining budget, MusicBrainz's
                   x-ratelimit-*, Retry-After).
  kind "http_body" a STREAMED response body read after the call returned (fetchart
                   downloads cover images this way): bytes and read time. Emitted
                   when the body is exhausted or dropped. Its time is also inside
                   the caller's span.
  kind "sleep"     a deliberate time.sleep: Discogs' 429 backoff
                   (`discogs_client.backoff`) and beets' own rate limiter among
                   them. `requested_ms` is what the caller asked for.
  kind "image"     one ArtResizer call (get_size, resize, reformat, compare...), with
                   the backend (PIL or ImageMagick, which runs a subprocess per call).
  kind "db"        one beets database transaction (the outermost one; nested ones
                   are part of it): `wait_ms` waiting for beets' single DB lock,
                   which another thread's transaction holds; `stmt_ms` running
                   its `n_stmt` SQL statements; `commit_ms` committing. `ms` is
                   all three plus Python time in between. Recorded when it ran
                   inside another span (`parent`: `move`, `library_add`...) and
                   wrote something or took 5 ms or more.
  kind "session"   the whole `beet import` run.

With `threaded: yes` (the default) the importer is a pipeline: each stage has its
own thread, so album N+1's lookup overlaps album N's file work. Stage times do not
add up to wall time. The stage whose busy time is closest to the wall time is the
bottleneck; that is what the report computes. A stage that works on several albums
at once (concurrent lookups) is busy for the union of its spans, not their sum.

Every record carries `self_ms` (its time minus its children's on the same thread)
and `parent`, so nested spans are never counted twice.
"""

import functools
import itertools
import json
import os
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from urllib.parse import urlsplit

import beets
from beets.plugins import BeetsPlugin

_local = threading.local()
_seq = itertools.count(1)
_emit_lock = threading.Lock()
_state = {
    "writer": None,       # opened lazily, so `beet ls` never creates the file
    "path": None,
    "max_bytes": 0,
    "run": uuid.uuid4().hex[:8],
    "meta_written": False,
    "installed": False,
    "disabled": False,    # set on the first write failure
    "http_timeout": None,  # (connect, read) for requests calls that set none
}

# `write`, not `try_write`: try_write calls write, and some callers (the patched
# lyrics plugin) call write directly.
_ITEM_ATTRS = ("move", "write")
_IMAGE_METHODS = (
    "resize", "deinterlace", "get_size", "get_format", "reformat", "compare",
    "write_metadata",
)
# Response headers worth keeping, matched case-insensitively by prefix.
_RATELIMIT_HEADERS = ("x-discogs-ratelimit", "x-ratelimit", "retry-after", "ratelimit")
# Modules whose own `from time import sleep` copy is swapped for the timed one.
_SLEEP_MODULE_PREFIXES = ("beets", "beetsplug", "discogs_client")
_SOURCE_METHODS = (
    "candidates", "item_candidates", "album_for_id", "track_for_id",
    "albums_for_ids", "tracks_for_ids",
)
# (method, span name). Wrapped on every task class that defines the method itself.
_TASK_METHODS = (
    ("lookup_candidates", "lookup"),
    ("choose_match", "choose"),
    ("add", "library_add"),
    ("manipulate_files", "files"),
    ("finalize", "finalize"),
)


# --------------------------------------------------------------------------- output


class _Writer:
    def __init__(self, path, max_bytes):
        # Rotate only at start-up, never mid-run: one run's records stay in one file.
        if max_bytes and os.path.exists(path):
            try:
                if os.path.getsize(path) >= max_bytes:
                    os.replace(path, path + ".1")
            except OSError:
                pass
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._fh = open(path, "a", encoding="utf-8")

    def write(self, line):
        self._fh.write(line + "\n")
        self._fh.flush()


def _meta():
    try:
        plugin_names = [p.name for p in beets.plugins.find_plugins()]
    except Exception:
        plugin_names = None
    return {
        "kind": "meta",
        "run": _state["run"],
        "t": round(time.time(), 3),
        "pid": os.getpid(),
        "argv": sys.argv[1:],
        "beets": getattr(beets, "__version__", None),
        "plugins": plugin_names,
        "threaded": _cfg_bool("threaded"),
        "import": {
            k: _cfg_bool("import", k)
            for k in ("move", "copy", "write", "quiet", "autotag")
        },
    }


def _cfg_bool(*keys):
    try:
        view = beets.config
        for k in keys:
            view = view[k]
        return view.get(bool)
    except Exception:
        return None


def _emit(record):
    """Write one record. Never raises: telemetry must not fail an import."""
    with _emit_lock:
        if _state["disabled"]:
            return
        try:
            if _state["writer"] is None:
                if not _state["path"]:
                    return
                _state["writer"] = _Writer(_state["path"], _state["max_bytes"])
            if not _state["meta_written"]:
                _state["meta_written"] = True
                _state["writer"].write(json.dumps(_meta(), default=str))
            _state["writer"].write(json.dumps(record, ensure_ascii=False, default=str))
        except OSError as exc:
            # Unwritable path or full disk: say so once and stop, rather than
            # retrying the open on every one of thousands of records.
            _state["disabled"] = True
            try:
                sys.stderr.write(f"beettiming: disabled, cannot write "
                                 f"{_state['path']}: {exc}\n")
            except Exception:
                pass
        except Exception:
            pass


# ---------------------------------------------------------------------------- spans


def _stack():
    stack = getattr(_local, "stack", None)
    if stack is None:
        stack = _local.stack = []
    return stack


def _task_ref(task):
    """(seq, path) for an import task, stable for the task's lifetime."""
    if task is None:
        return None
    try:
        seq = getattr(task, "_bt_seq", None)
        if seq is None:
            seq = next(_seq)
            task._bt_seq = seq
        paths = getattr(task, "paths", None) or []
        if paths:
            raw = paths[0]
        else:
            item = getattr(task, "item", None)
            raw = getattr(item, "path", None) or getattr(task, "toppath", None) or b""
        path = os.fsdecode(raw) if isinstance(raw, bytes) else str(raw)
        return (seq, path)
    except Exception:
        return None


@contextmanager
def _span(kind, name, plugin=None, task=None, **extra):
    """Time the body. Exceptions from the body propagate unchanged."""
    stack = _stack()
    parent = stack[-1] if stack else None
    ref = _task_ref(task) if task is not None else None
    if ref is None and parent is not None:
        ref = parent["task"]
    # Outermost span on an executor thread: the album and span of whoever
    # submitted the work (beets' per-lookup source fan-out, fastsources'
    # parallel candidate fetches), so it is labelled and nested as if inline.
    carried = getattr(_local, "carried", None) if parent is None else None
    if ref is None and carried is not None:
        ref = carried[0]
    parent_name = (parent["name"] if parent is not None
                   else carried[1] if carried is not None else None)
    frame = {"name": name if kind != "listener" else f"{plugin}:{name}",
             "task": ref, "child_ms": 0.0, "extra": dict(extra)}
    stack.append(frame)
    t0 = time.time()
    p0 = time.perf_counter()
    err = None
    try:
        yield frame
    except BaseException as exc:
        err = type(exc).__name__
        raise
    finally:
        ms = (time.perf_counter() - p0) * 1000.0
        stack.pop()
        try:
            if parent is not None:
                parent["child_ms"] += ms
            _emit(_record(kind, name, t0, ms, ms - frame["child_ms"], plugin,
                          parent_name, ref, err, frame["extra"]))
        except Exception:
            pass


def _record(kind, name, t0, ms, self_ms, plugin, parent_name, ref, err, extra):
    rec = {
        "kind": kind,
        "name": name,
        "run": _state["run"],
        "t": round(t0, 3),
        "ms": round(ms, 2),
        "self_ms": round(max(self_ms, 0.0), 2),
        "thread": threading.current_thread().name,
    }
    if plugin:
        rec["plugin"] = plugin
    if parent_name is not None:
        rec["parent"] = parent_name
    if ref is not None:
        rec["task"], rec["album"] = ref
    if err:
        rec["err"] = err
    rec.update(extra)
    return rec


def _mark(fn):
    fn._bt_wrapped = True
    return fn


def _wrapped(fn):
    return getattr(fn, "_bt_wrapped", False)


# ----------------------------------------------------------------------- installers


def _install_task_methods():
    from beets.importer import tasks as tasks_mod

    for klass in vars(tasks_mod).values():
        if not (isinstance(klass, type) and issubclass(klass, tasks_mod.BaseImportTask)):
            continue
        for attr, span_name in _TASK_METHODS:
            orig = klass.__dict__.get(attr)
            if orig is None or _wrapped(orig):
                continue
            setattr(klass, attr, _task_wrapper(orig, span_name))


def _task_wrapper(orig, span_name):
    @functools.wraps(orig)
    def wrapper(self, *args, **kwargs):
        with _span("task", span_name, task=self) as frame:
            result = orig(self, *args, **kwargs)
            if span_name == "lookup":
                _describe_lookup(self, frame)
            elif span_name == "choose":
                frame["extra"]["action"] = _enum_name(getattr(self, "choice_flag", None))
            elif span_name == "files":
                frame["extra"]["n_items"] = len(getattr(self, "old_paths", None) or [])
            return result
    return _mark(wrapper)


def _describe_lookup(task, frame):
    try:
        candidates = list(getattr(task, "candidates", None) or [])
        frame["extra"]["n_candidates"] = len(candidates)
        items = getattr(task, "items", None)
        frame["extra"]["n_items"] = (len(items) if items is not None
                                     else int(getattr(task, "item", None) is not None))
        frame["extra"]["rec"] = _enum_name(getattr(task, "rec", None))
        if candidates:
            info = getattr(candidates[0], "info", None)
            frame["extra"]["best_source"] = getattr(info, "data_source", None)
    except Exception:
        pass


def _enum_name(value):
    return getattr(value, "name", None) or (str(value) if value is not None else None)


def _install_duplicate_check():
    from beets.importer import stages

    orig = getattr(stages, "_resolve_duplicates", None)
    if orig is None or _wrapped(orig):
        return

    @functools.wraps(orig)
    def wrapper(session, task):
        with _span("task", "duplicate_check", task=task):
            return orig(session, task)

    # stages.user_query looks the name up in module globals at call time.
    stages._resolve_duplicates = _mark(wrapper)


def _install_items():
    from beets.library import Item

    for attr in _ITEM_ATTRS:
        orig = getattr(Item, attr, None)
        if orig is None or _wrapped(orig):
            continue
        setattr(Item, attr, _item_wrapper(orig, attr))


def _item_wrapper(orig, span_name):
    @functools.wraps(orig)
    def wrapper(self, *args, **kwargs):
        with _span("item", span_name):
            return orig(self, *args, **kwargs)
    return _mark(wrapper)


# A read-only transaction shorter than this is not recorded: beets runs one per
# query, thousands per album.
_DB_MIN_MS = 5.0
_DB_STATEMENTS = ("query", "mutate", "mutate_many", "script")


def _install_db():
    """Time beets' database transactions: the wait for its one DB lock, the SQL,
    the commit. The importer's stages share that lock, so a file move that waits
    on another album's library_add shows up here as `wait_ms`."""
    from beets.dbcore.db import Transaction

    orig_enter = Transaction.__dict__.get("__enter__")
    orig_exit = Transaction.__dict__.get("__exit__")
    if orig_enter is None or orig_exit is None or _wrapped(orig_enter):
        return

    @functools.wraps(orig_enter)
    def enter(self):
        tx = getattr(_local, "tx", None)
        if tx is not None:
            result = orig_enter(self)
            tx["depth"] += 1  # only once entered: a failed enter has no exit
            return result
        t0 = time.time()
        p0 = time.perf_counter()
        result = orig_enter(self)  # a root transaction: takes the DB lock
        _local.tx = {"depth": 1, "t0": t0, "p0": p0,
                     "wait": time.perf_counter() - p0, "n": 0, "stmt": 0.0,
                     "mutated": False}
        return result

    @functools.wraps(orig_exit)
    def exit_(self, exc_type, exc_value, traceback):
        tx = getattr(_local, "tx", None)
        if tx is None:
            return orig_exit(self, exc_type, exc_value, traceback)
        tx["depth"] -= 1
        if tx["depth"] > 0:
            return orig_exit(self, exc_type, exc_value, traceback)
        _local.tx = None
        c0 = time.perf_counter()
        try:
            return orig_exit(self, exc_type, exc_value, traceback)
        finally:
            try:
                _db_record(tx, time.perf_counter() - c0)
            except Exception:
                pass

    Transaction.__enter__ = _mark(enter)
    Transaction.__exit__ = _mark(exit_)
    for name in _DB_STATEMENTS:
        orig = Transaction.__dict__.get(name)
        if orig is not None and not _wrapped(orig):
            setattr(Transaction, name, _db_statement_wrapper(orig, name != "query"))


def _db_statement_wrapper(orig, mutates):
    @functools.wraps(orig)
    def wrapper(self, *args, **kwargs):
        tx = getattr(_local, "tx", None)
        if tx is None:
            return orig(self, *args, **kwargs)
        p0 = time.perf_counter()
        try:
            return orig(self, *args, **kwargs)
        finally:
            tx["n"] += 1
            tx["stmt"] += time.perf_counter() - p0
            tx["mutated"] = tx["mutated"] or mutates
    return _mark(wrapper)


def _db_record(tx, commit_s):
    ms = (time.perf_counter() - tx["p0"]) * 1000.0
    if not tx["mutated"] and ms < _DB_MIN_MS:
        return
    stack = _stack()
    if not stack:
        # Outside any timed work: `beet ls` and friends, which must not create
        # the file. Every importer step is inside a span.
        return
    parent = stack[-1]
    parent["child_ms"] += ms
    _emit(_record("db", "transaction", tx["t0"], ms, ms, None, parent["name"],
                  parent["task"], None,
                  {"wait_ms": round(tx["wait"] * 1000.0, 2),
                   "stmt_ms": round(tx["stmt"] * 1000.0, 2),
                   "commit_ms": round(commit_s * 1000.0, 2),
                   "n_stmt": tx["n"], "mutated": tx["mutated"]}))


def _install_session():
    from beets.importer import ImportSession

    orig = ImportSession.__dict__.get("run")
    if orig is None or _wrapped(orig):
        return

    @functools.wraps(orig)
    def wrapper(self, *args, **kwargs):
        with _span("session", "import"):
            return orig(self, *args, **kwargs)

    ImportSession.run = _mark(wrapper)


def _install_listeners(own_plugin):
    listeners = BeetsPlugin.listeners
    for event, handlers in list(listeners.items()):
        if event == "pluginload":
            continue
        for i, handler in enumerate(handlers):
            handlers[i] = _listener_wrapper(event, handler, own_plugin)

    # A plugin that registers a listener after load (some do, lazily).
    orig_register = BeetsPlugin.register_listener
    if _wrapped(orig_register):
        return

    @functools.wraps(orig_register)
    def register_listener(self, event, func):
        orig_register(self, event, func)
        if event == "pluginload":
            return
        handlers = BeetsPlugin.listeners[event]
        if handlers:
            handlers[-1] = _listener_wrapper(event, handlers[-1], own_plugin)

    BeetsPlugin.register_listener = _mark(register_listener)


def _listener_wrapper(event, handler, own_plugin):
    if _wrapped(handler):
        return handler
    raw = getattr(handler, "__wrapped__", handler)
    owner = getattr(raw, "__self__", None)
    if owner is own_plugin:
        return handler
    plugin_name = getattr(owner, "name", None) or getattr(raw, "__module__", "?")
    func_name = getattr(raw, "__name__", "?")

    def wrapper(**kwargs):
        with _span("listener", event, plugin=plugin_name, task=kwargs.get("task"),
                   func=func_name):
            return handler(**kwargs)

    wrapper.__name__ = func_name
    return _mark(wrapper)


def _install_plugin_stages(own_plugin):
    for plugin in beets.plugins.find_plugins():
        if plugin is own_plugin:
            continue
        for attr in ("early_import_stages", "import_stages"):
            stages = getattr(plugin, attr, None)
            if not stages:
                continue
            setattr(plugin, attr, [_stage_wrapper(plugin.name, f) for f in stages])


def _stage_wrapper(plugin_name, func):
    if _wrapped(func):
        return func
    func_name = getattr(func, "__name__", "?")

    # Plain (session, task) signature, and deliberately no functools.wraps: beets
    # inspects a stage's argspec to decide which arguments it may pass.
    def wrapper(session, task):
        with _span("stage", func_name, plugin=plugin_name, task=task):
            return func(session, task)

    wrapper.__name__ = func_name
    return _mark(wrapper)


def _install_sources():
    try:
        from beets.metadata_plugins import find_metadata_source_plugins
        sources = find_metadata_source_plugins()
    except Exception:
        return
    for plugin in sources:
        for method in _SOURCE_METHODS:
            orig = getattr(plugin, method, None)
            if orig is None or _wrapped(orig):
                continue
            setattr(plugin, method, _source_wrapper(plugin.name, method, orig))


def _source_wrapper(plugin_name, method, orig):
    @functools.wraps(orig)
    def wrapper(*args, **kwargs):
        with _span("source", method, plugin=plugin_name) as frame:
            result = orig(*args, **kwargs)
            # Generators do their work while iterated: drain inside the span, or
            # it would time only the call that created the generator.
            if result is not None and not isinstance(result, (list, tuple, dict)) \
                    and hasattr(result, "__iter__") and not hasattr(result, "items"):
                result = list(result)
            if isinstance(result, list):
                frame["extra"]["n"] = len(result)
            return result
    return _mark(wrapper)


def _current_context():
    """(album, span name) of this thread's innermost span, or what it carried."""
    stack = getattr(_local, "stack", None)
    if stack:
        return stack[-1]["task"], stack[-1]["name"]
    return getattr(_local, "carried", None)


def _install_executor():
    """Hand the submitting thread's album to work it puts on a ThreadPoolExecutor.

    beets fans each lookup out to the metadata sources on a fresh executor, whose
    threads can't see the lookup thread's span stack. Carrying the album with each
    submitted callable (rather than one global "album being looked up") keeps the
    labels right when several albums are looked up at once."""
    from concurrent.futures import ThreadPoolExecutor

    orig = ThreadPoolExecutor.submit
    if _wrapped(orig):
        return

    @functools.wraps(orig)
    def submit(self, fn, /, *args, **kwargs):
        context = _current_context()
        if context is None or context[0] is None:
            return orig(self, fn, *args, **kwargs)

        def carried(*a, **kw):
            previous = getattr(_local, "carried", None)
            _local.carried = context
            try:
                return fn(*a, **kw)
            finally:
                _local.carried = previous

        return orig(self, carried, *args, **kwargs)

    ThreadPoolExecutor.submit = _mark(submit)


def _with_default_timeout(timeout, default):
    """`timeout` with every missing part filled from `default` (connect, read).

    A None part means "block forever": python3-discogs-client sends
    `(None, None)` unless told otherwise, and one TLS handshake to
    api.discogs.com that never finished hung a whole import for hours
    (docs/handoff-beets-hang.md). `(None, None)` is truthy, so each part is
    checked. The connect part is the one that bounds the handshake: urllib3
    sets it on the socket before wrapping it in TLS. Explicit values are kept,
    and so is anything that isn't None or a 2-tuple (a urllib3 Timeout, say).
    """
    if default is None:
        return timeout
    if timeout is None:
        return default
    if isinstance(timeout, tuple) and len(timeout) == 2:
        connect, read = timeout
        return (default[0] if connect is None else connect,
                default[1] if read is None else read)
    return timeout


def _parse_http_timeout(value):
    """The `http_timeout` setting as (connect, read) seconds, or None for off.
    Accepts `[connect, read]` or one number for both. Raises ValueError."""
    if value is None or value is False:
        return None
    if isinstance(value, (list, tuple)):
        if len(value) != 2:
            raise ValueError("http_timeout wants [connect, read], got %r" % (value,))
        parsed = (float(value[0]), float(value[1]))
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        parsed = (float(value), float(value))
    else:
        raise ValueError("http_timeout wants [connect, read] or a number, got %r" % (value,))
    if min(parsed) <= 0:
        raise ValueError("http_timeout must be positive, got %r" % (value,))
    return parsed


def _install_http():
    try:
        import requests
        from requests.adapters import HTTPAdapter
    except Exception:
        return

    orig_send = requests.Session.send
    if not _wrapped(orig_send):
        @functools.wraps(orig_send)
        def send(self, request, **kwargs):
            # Before anything else, redirects included: this is what keeps a
            # stalled peer from hanging the import. It must not depend on the
            # timing output working.
            kwargs["timeout"] = _with_default_timeout(kwargs.get("timeout"),
                                                      _state["http_timeout"])
            # Redirects re-enter Session.send; time the outermost call only.
            if getattr(_local, "in_http", False):
                return orig_send(self, request, **kwargs)
            _local.in_http = True
            _local.wire = [0.0, 0]
            try:
                parts = urlsplit(request.url)
                # Path only: query strings can carry tokens (Discogs does).
                with _span("http", parts.hostname or "?", method=request.method,
                           path=(parts.path or "")[:160]) as frame:
                    try:
                        response = orig_send(self, request, **kwargs)
                        frame["extra"]["status"] = response.status_code
                        limits = _ratelimit_headers(response)
                        if limits:
                            frame["extra"]["rl"] = limits
                        return response
                    finally:
                        frame["extra"]["wire_ms"] = round(_local.wire[0], 2)
                        frame["extra"]["attempts"] = _local.wire[1]
            finally:
                _local.in_http = False
                _local.wire = None

        requests.Session.send = _mark(send)

    orig_adapter_send = HTTPAdapter.send
    if not _wrapped(orig_adapter_send):
        @functools.wraps(orig_adapter_send)
        def adapter_send(self, request, *args, **kwargs):
            p0 = time.perf_counter()
            try:
                return orig_adapter_send(self, request, *args, **kwargs)
            finally:
                wire = getattr(_local, "wire", None)
                if wire is not None:
                    wire[0] += (time.perf_counter() - p0) * 1000.0
                    wire[1] += 1

        HTTPAdapter.send = _mark(adapter_send)

    orig_iter_content = requests.Response.iter_content
    if not _wrapped(orig_iter_content):
        @functools.wraps(orig_iter_content)
        def iter_content(self, *args, **kwargs):
            chunks = orig_iter_content(self, *args, **kwargs)
            # Inside Session.send is a non-streamed body (requests reads it
            # there); the http span already covers it.
            if getattr(_local, "in_http", False):
                return chunks
            return _timed_body(self, chunks)

        requests.Response.iter_content = _mark(iter_content)


def _ratelimit_headers(response):
    try:
        return {k.lower(): v for k, v in response.headers.items()
                if k.lower().startswith(_RATELIMIT_HEADERS)}
    except Exception:
        return None


def _timed_body(response, chunks):
    """Yield `chunks` unchanged, timing only the reads (not the consumer's work
    between them), and emit one http_body record when the body is exhausted or
    the generator is dropped (as fetchart does after reading a header)."""
    stack = _stack()
    parent = stack[-1] if stack else None
    ref = parent["task"] if parent is not None else None
    parent_name = parent["name"] if parent is not None else None
    try:
        host = urlsplit(response.url).hostname or "?"
    except Exception:
        host = "?"
    t0 = time.time()
    ms = 0.0
    size = 0
    err = None
    try:
        while True:
            p0 = time.perf_counter()
            try:
                chunk = next(chunks)
            except StopIteration:
                ms += (time.perf_counter() - p0) * 1000.0
                return
            except BaseException as exc:
                ms += (time.perf_counter() - p0) * 1000.0
                err = type(exc).__name__
                raise
            ms += (time.perf_counter() - p0) * 1000.0
            size += len(chunk) if chunk else 0
            yield chunk
    finally:
        try:
            _emit(_record("http_body", host, t0, ms, ms, None, parent_name, ref, err,
                          {"bytes": size, "status": getattr(response, "status_code", None)}))
        except Exception:
            pass


def _install_sleeps():
    orig = time.sleep
    if _wrapped(orig):
        return
    timed = _mark(_sleep_wrapper(orig))
    time.sleep = timed
    # `from time import sleep` copies taken before this ran (discogs_client.utils'
    # backoff is one) still point at the original.
    for name, module in list(sys.modules.items()):
        if module is None or not name.startswith(_SLEEP_MODULE_PREFIXES):
            continue
        try:
            if getattr(module, "sleep", None) is orig:
                module.sleep = timed
        except Exception:
            pass


def _sleep_wrapper(orig):
    def sleep(seconds):
        try:
            requested = float(seconds)
        except Exception:
            requested = 0.0
        if requested <= 0:
            return orig(seconds)
        try:
            caller = sys._getframe(1)
            module = caller.f_globals.get("__name__", "?")
            name = ("discogs_client.backoff" if module == "discogs_client.utils"
                    else f"{module}.{caller.f_code.co_name}")
        except Exception:
            name = "?"
        with _span("sleep", name, requested_ms=round(requested * 1000.0, 2)):
            return orig(seconds)
    sleep.__name__ = "sleep"
    return sleep


def _install_images():
    from beets.util.artresizer import ArtResizer

    for method in _IMAGE_METHODS:
        orig = ArtResizer.__dict__.get(method)
        if orig is None or not callable(orig) or _wrapped(orig):
            continue
        setattr(ArtResizer, method, _image_wrapper(method, orig))


def _image_wrapper(method, orig):
    @functools.wraps(orig)
    def wrapper(self, *args, **kwargs):
        try:
            backend = getattr(self, "method", None)
            backend = str(backend() if callable(backend) else backend)
        except Exception:
            backend = None
        with _span("image", method, backend=backend):
            return orig(self, *args, **kwargs)
    return _mark(wrapper)


# --------------------------------------------------------------------------- plugin


class BeetTimingPlugin(BeetsPlugin):
    def __init__(self):
        super().__init__()
        self.config.add({
            "path": "",
            # Checked once at start-up. One older generation is kept as <path>.1.
            "max_bytes": 200 * 1024 * 1024,
            # (connect, read) seconds for any requests call made with no timeout
            # or a None part. null turns it off. Raise read, not connect, if
            # slow-but-working servers start timing out.
            "http_timeout": [10, 30],
        })
        path = self.config["path"].as_str() or os.path.join(
            beets.config.config_dir(), "beettiming.jsonl"
        )
        _state["path"] = os.path.expanduser(path)
        _state["max_bytes"] = self.config["max_bytes"].get(int)
        try:
            _state["http_timeout"] = _parse_http_timeout(self.config["http_timeout"].get())
        except (TypeError, ValueError) as exc:
            # A typo must not switch the hang protection off.
            _state["http_timeout"] = (10.0, 30.0)
            self._log.warning("beettiming: {}; using [10, 30]", exc)
        # Installed once every plugin has loaded, so their listeners, import stages
        # and metadata sources all exist to be wrapped.
        self.register_listener("pluginload", self._install)

    def _install(self, **_kwargs):
        if _state["installed"]:
            return
        _state["installed"] = True
        for install in (
            _install_task_methods,
            _install_duplicate_check,
            _install_items,
            _install_db,
            _install_session,
            lambda: _install_listeners(self),
            lambda: _install_plugin_stages(self),
            _install_sources,
            _install_executor,
            _install_http,
            _install_sleeps,
            _install_images,
        ):
            try:
                install()
            except Exception as exc:  # one broken hook must not cost the others
                self._log.warning("beettiming: could not install a hook: {}", exc)
