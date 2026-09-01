"""Exit address family and per-probe exit sampling.

The three known rotating-residential endpoints (auau, au-stream, hng) return a
different address per request and some of those addresses are IPv6. Since
MusicBrainz is unreachable over IPv6, such an endpoint can verify perfectly on
one request and then black-hole the next -- so what is measured here is the
SAMPLES, not a single address.
"""
from manager.config import load_config
from manager.exitcheck import (
    DISCOGS_URL,
    MB_URL,
    TRACE_URL,
    ProbeResult,
    check_exit,
    check_exit_settled,
)

CFG = load_config(None, env={})
CFG_V6_OK = load_config(None, env={"ROTATOR_ALLOW_IPV6_EXITS": "true"})


class FakeResponse:
    def __init__(self, status_code=200, text="", headers=None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}


class SequenceSession:
    """Like the FakeSession in test_exitcheck, but the trace can differ per call.

    A rotating pool is defined by giving a different answer to the same request,
    so a fixture that can only return one trace body cannot express one.
    """

    def __init__(self, trace_ips, *, mb=None, discogs=None):
        self.trace_ips = list(trace_ips)
        self.mb = mb or FakeResponse(200, "{}")
        self.discogs = discogs or FakeResponse(
            200, "{}", {"X-Discogs-Ratelimit-Remaining": "25"})
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append(url)
        if url == TRACE_URL:
            # Repeat the last one if a caller asks for more than we scripted, so
            # a test only has to script the samples it cares about.
            nxt = self.trace_ips[0] if len(self.trace_ips) == 1 else self.trace_ips.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return FakeResponse(200, f"fl=abc\nip={nxt}\nts=1.0\n")
        if url == MB_URL:
            return self.mb
        return self.discogs

    def trace_calls(self):
        return [u for u in self.calls if u == TRACE_URL]


def test_every_sampled_exit_address_is_reported():
    """Today check_exit takes 3 trace samples and keeps only the last address.

    Those two discarded samples are the whole rotation signal, already paid for.
    """
    session = SequenceSession(["203.0.113.1", "203.0.113.2", "203.0.113.3"])
    result = check_exit("http://p:8888", "auau", host_egress_ip="198.51.100.1",
                        cfg=CFG, session=session)
    assert result.exit_ips == ("203.0.113.1", "203.0.113.2", "203.0.113.3")


def test_a_fixed_exit_reports_one_repeated_address():
    session = SequenceSession(["203.0.113.7"])
    result = check_exit("http://p:8888", "de-dus1", host_egress_ip="198.51.100.1",
                        cfg=CFG, session=session)
    assert result.status == "ok"
    assert set(result.exit_ips) == {"203.0.113.7"}


def test_sample_count_defaults_to_the_configured_three():
    session = SequenceSession(["203.0.113.7"])
    check_exit("http://p:8888", "de-dus1", host_egress_ip="198.51.100.1",
               cfg=CFG, session=session)
    assert len(session.trace_calls()) == 3


def test_a_burst_takes_the_requested_number_of_samples():
    session = SequenceSession(["203.0.113.7"])
    check_exit("http://p:8888", "new-endpoint", host_egress_ip="198.51.100.1",
               cfg=CFG, session=session, samples=8)
    assert len(session.trace_calls()) == 8


def test_ipv6_exit_is_its_own_verdict_when_ipv4_only():
    session = SequenceSession(["2a02:c7f:1234::1"])
    result = check_exit("http://p:8888", "auau", host_egress_ip="198.51.100.1",
                        cfg=CFG, session=session)
    assert result.status == "ipv6"


def test_ipv6_verdict_does_not_spend_a_musicbrainz_request():
    """MusicBrainz is unreachable over IPv6, so asking would record a false `dead`.

    The endpoint is not broken -- it is the wrong address family -- and that
    distinction is what keeps the penalty ladder honest.
    """
    session = SequenceSession(["2a02:c7f:1234::1"])
    check_exit("http://p:8888", "auau", host_egress_ip="198.51.100.1",
               cfg=CFG, session=session)
    assert MB_URL not in session.calls
    assert DISCOGS_URL not in session.calls


def test_ipv6_verdict_stops_sampling_immediately():
    """One v6 sighting is decisive, so the remaining samples buy nothing."""
    session = SequenceSession(["203.0.113.1", "2a02:c7f:1234::1", "203.0.113.3"])
    check_exit("http://p:8888", "auau", host_egress_ip="198.51.100.1",
               cfg=CFG, session=session, samples=8)
    assert len(session.trace_calls()) == 2


def test_ipv6_verdict_still_reports_the_addresses_it_saw():
    session = SequenceSession(["203.0.113.1", "2a02:c7f:1234::1"])
    result = check_exit("http://p:8888", "auau", host_egress_ip="198.51.100.1",
                        cfg=CFG, session=session, samples=8)
    assert result.exit_ips == ("203.0.113.1", "2a02:c7f:1234::1")


def test_allowing_ipv6_lets_a_v6_exit_be_judged_on_reachability():
    session = SequenceSession(["2a02:c7f:1234::1"])
    result = check_exit("http://p:8888", "auau", host_egress_ip="198.51.100.1",
                        cfg=CFG_V6_OK, session=session)
    assert result.status == "ok"


def test_allowing_ipv6_still_fetches_the_real_upstreams():
    session = SequenceSession(["2a02:c7f:1234::1"])
    check_exit("http://p:8888", "auau", host_egress_ip="198.51.100.1",
               cfg=CFG_V6_OK, session=session)
    assert MB_URL in session.calls


def test_a_failure_during_a_burst_fails_the_probe():
    """Operator's call: a fetch that dies at sample 4 is evidence about the
    endpoint, not noise to be tolerated. Bench it like any other dead probe."""
    session = SequenceSession(
        ["203.0.113.1", "203.0.113.1", "203.0.113.1", ConnectionError("reset")])
    result = check_exit("http://p:8888", "flaky", host_egress_ip="198.51.100.1",
                        cfg=CFG, session=session, samples=8)
    assert result.status == "dead"


def test_a_leak_is_still_a_leak_ahead_of_the_family_check():
    session = SequenceSession(["198.51.100.1"])
    result = check_exit("http://p:8888", "uk-01", host_egress_ip="198.51.100.1",
                        cfg=CFG, session=session)
    assert result.status == "leak"


def test_a_retry_does_not_repeat_the_admission_burst():
    """The burst buys evidence, and a failed attempt's evidence is discarded --
    only the final attempt's samples are recorded. So repeating 8 samples on
    every retry inside the settle budget spends fetches that cannot be used."""
    asked = []

    def checker(proxy_url, host, *, host_egress_ip, cfg, session=None, samples=None):
        asked.append(samples)
        return ProbeResult(host, "dead", detail="still handshaking")

    # Advances past the deadline on the third read, so the loop makes 3 attempts.
    clock = iter([0.0, 1.0, 2.0, 999.0, 1000.0]).__next__
    check_exit_settled("http://p:8888", "new-endpoint", host_egress_ip=None, cfg=CFG,
                       budget_seconds=10, settle_seconds=0, sleep=lambda _s: None,
                       clock=clock, checker=checker, samples=8)

    assert asked[0] == 8, "the first attempt still fills the evidence budget"
    assert all(a == CFG.exit_samples for a in asked[1:]), \
        f"retries must drop to the free sample count, got {asked}"
