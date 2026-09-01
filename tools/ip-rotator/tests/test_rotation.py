"""Sticky rotation classification.

A rotating residential pool hands out a different address per request, so it can
verify clean on the request that wins it a lane and serve IPv6 on the next one.
Nothing measured at a single instant can vouch for such an endpoint, which is
why every signal here is STICKY: once seen, it stands until an operator clears
it, not until the next probe happens to look tidy.
"""
from manager.config import load_config
from manager.state import EndpointRecord, State, iso

CFG = load_config(None, env={})
CFG_V6_OK = load_config(None, env={"ROTATOR_ALLOW_IPV6_EXITS": "true"})
T0 = 1_756_000_000.0

V4A, V4B, V4C = "203.0.113.1", "203.0.113.2", "203.0.113.3"
V6 = "2a02:c7f:1234::1"


def probe_ok(state, host, samples, *, now=T0, cfg=CFG, status="ok"):
    state.record_probe(host, status, 100.0, samples[-1] if samples else None,
                       25, now, cfg, exit_ips=tuple(samples))


# ---- within-probe variation -----------------------------------------

def test_two_addresses_in_one_probe_is_rotation():
    """The definitive signal: auau returned 8 different addresses in 8 requests."""
    state = State()
    probe_ok(state, "auau", [V4A, V4B, V4C])
    assert state.record("auau").rotating is True


def test_within_probe_variation_names_itself_as_the_reason():
    state = State()
    probe_ok(state, "auau", [V4A, V4B, V4C])
    assert state.record("auau").rotating_reason == "within-probe"


def test_one_repeated_address_is_not_rotation():
    state = State()
    probe_ok(state, "de-dus1", [V4A, V4A, V4A])
    assert state.record("de-dus1").rotating is False


# ---- accumulated distinct addresses ---------------------------------

def test_a_single_re_addressing_is_not_rotation():
    """Two addresses across a lifetime is a server that moved, not a pool."""
    state = State()
    probe_ok(state, "uk-01", [V4A, V4A, V4A])
    probe_ok(state, "uk-01", [V4B, V4B, V4B])
    assert state.record("uk-01").rotating is False


def test_a_third_distinct_address_over_time_is_rotation():
    state = State()
    probe_ok(state, "uk-01", [V4A, V4A, V4A])
    probe_ok(state, "uk-01", [V4B, V4B, V4B])
    probe_ok(state, "uk-01", [V4C, V4C, V4C])
    rec = state.record("uk-01")
    assert (rec.rotating, rec.rotating_reason) == (True, "distinct-exits")


# ---- the A-record tell ----------------------------------------------

def test_an_exit_off_its_own_a_record_is_rotation():
    """Measured on the live pool: 40 of the 43 endpoints with both an exit and
    A records egress from their own A record, and the 3 that do not are exactly
    the known rotators. It is the earliest signal -- it fires on probe one."""
    state = State()
    state.record("hng").resolved_ips = ["203.0.113.14"]
    probe_ok(state, "hng", ["203.0.113.13"] * 3)
    rec = state.record("hng")
    assert (rec.rotating, rec.rotating_reason) == (True, "off-a-record")


def test_an_exit_matching_its_a_record_is_not_rotation():
    state = State()
    state.record("de-dus1").resolved_ips = [V4A]
    probe_ok(state, "de-dus1", [V4A, V4A, V4A])
    assert state.record("de-dus1").rotating is False


def test_an_endpoint_with_no_a_records_is_never_judged_by_that_tell():
    """Absence of evidence. resolved_ips was empty for 9 of 14 lane endpoints
    before _ensure_resolved existed, and benching those would have been wrong."""
    state = State()
    probe_ok(state, "unresolved", [V4A, V4A, V4A])
    assert state.record("unresolved").rotating is False


# ---- IPv6 ------------------------------------------------------------

def test_an_ipv6_sighting_is_rotation():
    state = State()
    state.record_probe("auau", "ipv6", 100.0, V6, None, T0, CFG, exit_ips=(V6,))
    rec = state.record("auau")
    assert (rec.rotating, rec.rotating_reason) == (True, "ipv6")


def test_an_ipv6_sighting_is_recorded_for_the_report():
    state = State()
    state.record_probe("auau", "ipv6", 100.0, V6, None, T0, CFG, exit_ips=(V6,))
    rec = state.record("auau")
    assert rec.last_ipv6_exit == V6
    assert rec.ipv6_hits == 1
    assert rec.last_ipv6_at is not None


def test_an_ipv6_verdict_is_not_a_failure():
    """It must not climb the penalty ladder: a penalised endpoint is skipped by
    the sweep, which would end the very watching this feature exists to do."""
    state = State()
    state.record_probe("auau", "ipv6", 100.0, V6, None, T0, CFG, exit_ips=(V6,))
    rec = state.record("auau")
    assert rec.fail_count == 0
    assert rec.penalty_level == 0
    assert rec.penalty_until is None


def test_an_ipv6_verdict_is_not_a_success_either():
    state = State()
    state.record_probe("auau", "ipv6", 100.0, V6, None, T0, CFG, exit_ips=(V6,))
    assert state.record("auau").success_count == 0


def test_an_ipv6_verdict_leaves_the_last_known_usable_address_alone():
    """rec.exit_ip feeds live_exit_ips() and duplicate detection, so it must
    stay the last address that actually worked."""
    state = State()
    probe_ok(state, "auau", [V4A, V4A, V4A])
    state.record_probe("auau", "ipv6", 100.0, V6, None, T0, CFG, exit_ips=(V6,))
    assert state.record("auau").exit_ip == V4A


def test_ipv6_still_counts_when_v6_lanes_are_allowed():
    """The list stays maintained in both modes -- allowing v6 changes what is
    BENCHED, not what is recorded."""
    state = State()
    probe_ok(state, "auau", [V6, V6, V6], cfg=CFG_V6_OK)
    assert state.record("auau").ipv6_hits == 3


# ---- stickiness ------------------------------------------------------

def test_a_clean_probe_does_not_clear_the_flag():
    state = State()
    probe_ok(state, "auau", [V4A, V4B, V4C])
    probe_ok(state, "auau", [V4A, V4A, V4A])
    assert state.record("auau").rotating is True


def test_the_original_reason_survives_a_later_signal():
    state = State()
    state.record("hng").resolved_ips = ["203.0.113.14"]
    probe_ok(state, "hng", ["203.0.113.13"] * 3)
    state.record_probe("hng", "ipv6", 100.0, V6, None, T0, CFG, exit_ips=(V6,))
    assert state.record("hng").rotating_reason == "off-a-record"


def test_probes_since_rotation_counts_the_case_for_re_homing():
    """The evidence for 'the provider moved it onto a fixed datacentre IP'.
    It informs an operator decision; it never lifts the bench on its own."""
    state = State()
    probe_ok(state, "auau", [V4A, V4B, V4C])
    probe_ok(state, "auau", [V4A, V4A, V4A])
    probe_ok(state, "auau", [V4A, V4A, V4A])
    assert state.record("auau").probes_since_rotation == 2


def test_fresh_rotation_evidence_resets_that_counter():
    state = State()
    probe_ok(state, "auau", [V4A, V4B, V4C])
    probe_ok(state, "auau", [V4A, V4A, V4A])
    probe_ok(state, "auau", [V4B, V4C, V4A])
    assert state.record("auau").probes_since_rotation == 0


# ---- the sample budget ----------------------------------------------

def test_an_unmeasured_endpoint_gets_the_full_burst():
    assert State().samples_for("brand-new", CFG) == 8


def test_a_measured_endpoint_falls_back_to_the_free_samples():
    state = State()
    probe_ok(state, "de-dus1", [V4A] * 8)
    assert state.samples_for("de-dus1", CFG) == 3


def test_a_partly_measured_endpoint_asks_only_for_the_shortfall():
    state = State()
    probe_ok(state, "de-dus1", [V4A] * 5)
    assert state.samples_for("de-dus1", CFG) == 3


def test_the_budget_is_filled_by_a_failed_probe_too():
    """A probe that dies at sample 4 still proved three addresses. Discarding
    them would let a flaky endpoint burst forever."""
    state = State()
    probe_ok(state, "flaky", [V4A, V4A, V4A], status="dead")
    assert state.record("flaky").exit_samples == 3


# ---- persistence -----------------------------------------------------

def test_an_older_state_file_loads_without_the_new_fields(tmp_path):
    """The live accumulator has 65 endpoints and must never need a reseed."""
    p = tmp_path / "state.json"
    p.write_text('{"version": 1, "endpoints": {"uk-01": {"success_count": 4}},'
                 ' "lanes": {}, "swaps": []}')
    state = State.load(str(p))
    rec = state.endpoints["uk-01"]
    assert rec.success_count == 4
    assert rec.rotating is False
    assert rec.exit_ips_seen == []


def test_the_flag_survives_a_save_and_load(tmp_path):
    p = tmp_path / "state.json"
    state = State()
    probe_ok(state, "auau", [V4A, V4B, V4C])
    state.save(str(p))
    assert State.load(str(p)).endpoints["auau"].rotating is True


def test_the_seen_address_list_is_bounded(tmp_path):
    """A rotator produces a new address per request forever; the state file is
    written every tick and must not grow without limit."""
    state = State()
    for i in range(200):
        probe_ok(state, "auau", [f"203.0.113.{i % 250}"])
    assert len(state.record("auau").exit_ips_seen) <= EndpointRecord.EXIT_IPS_SEEN_LIMIT


def test_the_classification_warning_names_the_endpoint(caplog):
    """A warning that cannot say WHICH endpoint was benched is not a record of
    anything -- and exit_ip is None on an endpoint whose first probe classified
    it, which is the common case."""
    state = State()
    with caplog.at_level("WARNING"):
        probe_ok(state, "auau.vpn-provider.example", [V4A, V4B, V4C])
    assert "auau.vpn-provider.example" in caplog.text


def test_the_time_of_the_latest_signal_is_recorded():
    """probes_since_rotation reads 0 forever for an endpoint that keeps tripping
    a signal (off-a-record does, every probe), so on its own it cannot say
    whether evidence is fresh or the endpoint was flagged months ago."""
    state = State()
    probe_ok(state, "auau", [V4A, V4B, V4C], now=T0)
    assert state.record("auau").last_signal_at is not None


def test_a_later_signal_moves_that_time_while_the_original_since_stands():
    state = State()
    probe_ok(state, "auau", [V4A, V4B, V4C], now=T0)
    probe_ok(state, "auau", [V4A, V4B, V4C], now=T0 + 7200)
    rec = state.record("auau")
    assert rec.rotating_since != rec.last_signal_at
    assert rec.last_signal_at == iso(T0 + 7200)


def test_a_quiet_probe_leaves_the_signal_time_alone():
    state = State()
    probe_ok(state, "auau", [V4A, V4B, V4C], now=T0)
    probe_ok(state, "auau", [V4A, V4A, V4A], now=T0 + 7200)
    assert state.record("auau").last_signal_at == iso(T0)


def test_a_probe_that_saw_no_addresses_is_not_evidence_of_stability():
    """Seen live: hng's probes_since_rotation went to 1 on a probe that died
    before the trace stage. A dead endpoint would drift towards looking settled
    while actually being unreachable -- the counter must move only on evidence."""
    state = State()
    probe_ok(state, "auau", [V4A, V4B, V4C], now=T0)
    state.record_probe("auau", "dead", None, None, None, T0 + 60, CFG, exit_ips=())
    assert state.record("auau").probes_since_rotation == 0


def test_a_probe_that_saw_addresses_and_no_rotation_still_counts():
    state = State()
    probe_ok(state, "auau", [V4A, V4B, V4C], now=T0)
    probe_ok(state, "auau", [V4A, V4A, V4A], now=T0 + 60)
    assert state.record("auau").probes_since_rotation == 1
