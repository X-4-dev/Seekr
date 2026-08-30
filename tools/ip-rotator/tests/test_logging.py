"""The per-probe log line, and the formatter that has to survive it.

These lines are the only per-probe record that outlives the tick: the state
file keeps cumulative counters, so it can tell you an endpoint's failure rate
but never the sequence that produced it. They are written to be read back by
machine days later, so both halves matter -- the fields being right, and the
line being parseable at all.
"""
import json
import logging

from manager.__main__ import JsonFormatter
from manager.config import load_config
from manager.state import State, iso

CFG = load_config(None, env={})
T0 = 1_756_000_000.0


def make_record(msg, args=(), **extra):
    record = logging.LogRecord("rotator.state", logging.INFO, __file__, 1,
                               msg, args, None)
    for key, value in extra.items():
        setattr(record, key, value)
    return record


# ---- the formatter --------------------------------------------------------


def test_formatter_emits_the_three_base_keys():
    out = json.loads(JsonFormatter().format(make_record("hello")))
    assert out["level"] == "INFO"
    assert out["msg"] == "hello"
    assert out["ts"]  # asctime, same shape the old format string emitted


def test_formatter_escapes_quotes_and_backslashes():
    """The regression that motivated replacing the format string.

    It interpolated %(message)s straight into a JSON string literal, so this
    message produced a line no parser could read -- and probe lines carry
    failure detail text, which is exactly where a quote shows up.
    """
    nasty = 'trace "failed" for C:\\path and a \n newline'
    out = json.loads(JsonFormatter().format(make_record(nasty)))
    assert out["msg"] == nasty


def test_formatter_interpolates_args_before_serialising():
    out = json.loads(JsonFormatter().format(make_record("lane %s on %s", (9, "a.example"))))
    assert out["msg"] == "lane 9 on a.example"


def test_formatter_merges_structured_fields():
    record = make_record("probe ok", fields={"event": "probe", "latency_ms": 43.9})
    out = json.loads(JsonFormatter().format(record))
    assert out["event"] == "probe" and out["latency_ms"] == 43.9
    assert out["msg"] == "probe ok", "fields must not displace the base keys"


def test_formatter_tolerates_a_record_with_no_fields():
    out = json.loads(JsonFormatter().format(make_record("plain")))
    assert set(out) == {"ts", "level", "msg"}


# ---- what a probe records -------------------------------------------------


def probe_records(caplog):
    """Only the probe lines.

    caplog's handler sits on the root logger, so under an ambient INFO level
    (`--log-level=INFO`, or any earlier test that lowered it) it also collects
    records from other loggers. Selecting by `event` keeps these assertions
    about probe logging rather than about whatever else happened to log.
    """
    return [r for r in caplog.records if getattr(r, "fields", {}).get("event") == "probe"]


def fields_from(caplog):
    records = probe_records(caplog)
    assert len(records) == 1, "exactly one line per probe"
    return records[0].fields


def test_successful_probe_logs_the_measurement(caplog):
    caplog.set_level(logging.INFO, logger="rotator.state")
    State().record_probe("a.example", "ok", 43.978, "203.0.113.1", 25, T0, CFG,
                         context="sweep")

    fields = fields_from(caplog)
    assert fields["event"] == "probe"
    assert fields["status"] == "ok"
    assert fields["host"] == "a.example"
    assert fields["context"] == "sweep"
    assert fields["exit_ip"] == "203.0.113.1"
    assert fields["latency_ms"] == 44.0
    assert fields["discogs_remaining"] == 25
    assert fields["penalty_level"] == 0 and fields["penalty_until"] is None
    assert fields["success_count"] == 1 and fields["fail_count"] == 0


def test_failed_probe_logs_the_penalty_it_just_applied(caplog):
    """The half of the record the state file cannot give you later.

    penalty_until is what took the endpoint out of the pool; without it a
    reviewer sees the failure and has to infer the consequence.
    """
    caplog.set_level(logging.INFO, logger="rotator.state")
    state = State()
    state.record_probe("a.example", "dead", None, None, None, T0, CFG,
                       detail="trace fetch failed: ProxyError", context="swap-verify",
                       lane=9)

    fields = fields_from(caplog)
    assert fields["status"] == "dead"
    assert fields["lane"] == 9 and fields["context"] == "swap-verify"
    assert fields["detail"] == "trace fetch failed: ProxyError"
    assert fields["penalty_level"] == 1
    assert fields["penalty_until"] == iso(T0 + CFG.penalty_ladder_seconds[0])
    assert fields["fail_count"] == 1


def test_failed_probe_does_not_log_a_stale_exit_ip(caplog):
    """A failure must not report the last known good address as this probe's.

    EndpointRecord.exit_ip is only overwritten on success, so reading it here
    would make a dead endpoint log a perfectly healthy-looking exit.
    """
    state = State()
    caplog.set_level(logging.INFO, logger="rotator.state")
    state.record_probe("a.example", "ok", 40.0, "203.0.113.1", 25, T0, CFG)
    # The successful probe is setup, not the subject. Clearing is what makes
    # this deterministic: relying on it being below the capture level passes
    # alone and fails under an ambient INFO level.
    caplog.clear()

    state.record_probe("a.example", "dead", None, None, None, T0 + 1, CFG)

    assert state.endpoints["a.example"].exit_ip == "203.0.113.1"  # still remembered
    assert fields_from(caplog)["exit_ip"] is None                 # but not claimed


def test_blocked_probe_logs_the_longer_floor(caplog):
    caplog.set_level(logging.INFO, logger="rotator.state")
    State().record_probe("a.example", "blocked", None, None, None, T0, CFG)

    fields = fields_from(caplog)
    assert fields["status"] == "blocked"
    assert fields["penalty_until"] == iso(T0 + CFG.blocked_penalty_floor_seconds)


def test_leak_logs_the_address_that_leaked(caplog):
    caplog.set_level(logging.INFO, logger="rotator.state")
    State().record_probe("a.example", "leak", 12.0, "203.0.113.15", None, T0, CFG,
                         detail="exit IP equals the host's own egress",
                         context="lane-verify", lane=3)

    fields = fields_from(caplog)
    assert fields["status"] == "leak" and fields["exit_ip"] == "203.0.113.15"
    assert fields["lane"] == 3


def test_probe_line_survives_the_formatter_end_to_end(caplog):
    """The two halves together: a real probe record must serialise cleanly."""
    caplog.set_level(logging.INFO, logger="rotator.state")
    State().record_probe("a.example", "dead", None, None, None, T0, CFG,
                         detail='trace "failed": C:\\x', context="sweep")

    out = json.loads(JsonFormatter().format(caplog.records[0]))
    assert out["event"] == "probe" and out["status"] == "dead"
    assert out["detail"] == 'trace "failed": C:\\x'
    assert "probe dead a.example" in out["msg"]


def test_message_summarises_without_needing_the_fields(caplog):
    """Whoever is tailing this by eye should not have to read JSON keys."""
    caplog.set_level(logging.INFO, logger="rotator.state")
    state = State()
    state.record_probe("a.example", "ok", 43.9, "203.0.113.1", 25, T0, CFG,
                       context="lane-verify", lane=9)
    assert caplog.records[0].getMessage() == (
        "probe ok a.example (lane-verify lane 9) 203.0.113.1 44ms")

    caplog.clear()
    state.record_probe("a.example", "dead", None, None, None, T0, CFG,
                       detail="boom", context="sweep")
    assert caplog.records[0].getMessage() == (
        "probe dead a.example (sweep): boom -> penalty 1")


def test_formatter_matches_the_existing_corpus_byte_for_byte():
    """A line with no fields must look exactly like the format string's output.

    Eight months of manager logs are in the old shape; a reviewer parsing a
    mixed file should not have to special-case where the change landed.
    """
    line = JsonFormatter().format(make_record("reconciled 0 lane(s) from disk"))
    ts = json.loads(line)["ts"]
    assert line == (
        f'{{"ts":"{ts}","level":"INFO","msg":"reconciled 0 lane(s) from disk"}}')


# ---- logging must never take down its caller -----------------------------


class ExplodingHandler(logging.Handler):
    """A handler whose emit() raises outside logging's own guard.

    StreamHandler catches stream and formatter failures itself (ENOSPC and a
    closed stream were both verified to survive). A handler that raises from
    emit() is the case logging does NOT absorb, and it propagates all the way
    out of the caller.
    """

    def emit(self, record):
        raise RuntimeError("handler exploded")


def test_a_failing_handler_cannot_break_a_probe(capsys):
    """record_probe runs inside swap.py's transaction.

    An exception raised between restarting a lane's container and committing
    the lane would abandon the swap and leave the lane drained. A lost log
    line costs nothing by comparison.
    """
    probe_log = logging.getLogger("rotator.state")
    handler = ExplodingHandler()
    probe_log.addHandler(handler)
    # Without this the INFO record is filtered before it ever reaches a
    # handler, the handler never raises, and the test passes for the wrong
    # reason -- which is exactly what it did on the first run.
    previous = probe_log.level
    probe_log.setLevel(logging.INFO)
    try:
        state = State()
        state.record_probe("a.example", "dead", None, None, None, T0, CFG,
                           context="swap-verify", lane=9)
    finally:
        probe_log.removeHandler(handler)
        probe_log.setLevel(previous)

    assert state.endpoints["a.example"].fail_count == 1, "the state must still be recorded"
    assert state.endpoints["a.example"].penalty_level == 1, "and the penalty applied"
    assert "probe logging failed" in capsys.readouterr().err, "but it must not be silent"


def test_an_unserialisable_field_degrades_instead_of_losing_the_line():
    """A TypeError in the formatter is swallowed by the handler.

    Without default=str the whole line vanishes, and nothing in the log says
    why -- for records whose entire purpose is to be read back later.
    """
    record = make_record("probe ok", fields={"event": "probe", "when": object()})
    out = json.loads(JsonFormatter().format(record))
    assert out["event"] == "probe"
    assert "object object at" in out["when"], "the value degrades to its repr"
