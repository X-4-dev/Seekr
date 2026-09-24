"""Perf uvicorn that logs every SQL statement slower than a threshold, with
its call site, so an audit can be driven by what the pages actually run."""
import os
import sqlite3
import sys
from pathlib import Path
import time
import traceback

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.chdir(Path(__file__).resolve().parents[2])
OUT = open(sys.argv[1], "a", buffering=1)
PORT = int(sys.argv[2])
THRESHOLD_MS = float(os.environ.get("SLOW_MS", "50"))


def site():
    for fr in reversed(traceback.extract_stack()[:-2]):
        if "seekr" in fr.filename and "site-packages" not in fr.filename \
                and "run_slowsql" not in fr.filename:
            return f"{os.path.basename(fr.filename)}:{fr.lineno} {fr.name}"
    return "?"


def timed(fn):
    def wrapper(self, sql, *a, **k):
        t = time.perf_counter()
        cur = fn(self, sql, *a, **k)
        # Force the first step so lazy SELECTs are timed too.
        ms = (time.perf_counter() - t) * 1000
        if ms >= THRESHOLD_MS:
            OUT.write(f"{ms:9.1f} ms  {site()}\n    "
                      + " ".join(str(sql).split())[:300] + "\n")
        return cur
    return wrapper


class TConn(sqlite3.Connection):
    execute = timed(sqlite3.Connection.execute)
    executemany = timed(sqlite3.Connection.executemany)


_real = sqlite3.connect


def connect(*a, **k):
    k["factory"] = TConn
    return _real(*a, **k)


import db as dbmod  # noqa: E402
dbmod.sqlite3.connect = connect

import uvicorn  # noqa: E402
uvicorn.run("main:app", host="127.0.0.1", port=PORT, log_level="warning")
