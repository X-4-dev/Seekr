import requests

from manager.config import load_config
from manager.exitcheck import (
    DISCOGS_URL,
    MB_URL,
    TRACE_URL,
    check_exit,
    detect_host_egress_ip,
    parse_trace_ip,
)

CFG = load_config(None, env={})
TRACE_BODY = "fl=abc\nh=www.cloudflare.com\nip=203.0.113.7\nts=1.0\n"


class FakeResponse:
    def __init__(self, status_code=200, text="", headers=None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}


class FakeSession:
    """Maps a URL to a FakeResponse, or to an exception instance to raise."""

    def __init__(self, mapping):
        self.mapping = mapping
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        outcome = self.mapping[url]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def healthy(trace_ip="203.0.113.7", remaining="58"):
    return FakeSession({
        TRACE_URL: FakeResponse(200, TRACE_BODY.replace("203.0.113.7", trace_ip)),
        MB_URL: FakeResponse(200, "{}"),
        DISCOGS_URL: FakeResponse(200, "{}", {"X-Discogs-Ratelimit-Remaining": remaining}),
    })


def test_parse_trace_ip():
    assert parse_trace_ip(TRACE_BODY) == "203.0.113.7"
    assert parse_trace_ip("no ip line here") is None


def test_healthy_endpoint_is_ok():
    result = check_exit("http://vpn-probe:8888", "uk-01", host_egress_ip="198.51.100.1",
                        cfg=CFG, session=healthy())
    assert result.status == "ok"
    assert result.exit_ip == "203.0.113.7"
    assert result.discogs_remaining == 58
    assert result.latency_ms is not None


def test_requests_go_through_the_proxy():
    session = healthy()
    check_exit("http://vpn-probe:8888", "uk-01", host_egress_ip="198.51.100.1",
               cfg=CFG, session=session)
    for _, kwargs in session.calls:
        assert kwargs["proxies"] == {
            "http": "http://vpn-probe:8888", "https": "http://vpn-probe:8888"
        }


def test_exit_ip_equal_to_host_is_a_leak():
    result = check_exit("http://vpn-probe:8888", "uk-01", host_egress_ip="203.0.113.7",
                        cfg=CFG, session=healthy())
    assert result.status == "leak"


def test_trace_failure_is_dead():
    session = FakeSession({TRACE_URL: requests.exceptions.ConnectTimeout("nope")})
    result = check_exit("http://vpn-probe:8888", "uk-01", host_egress_ip="198.51.100.1",
                        cfg=CFG, session=session)
    assert result.status == "dead"
    assert "trace" in result.detail


def test_upstream_403_is_blocked():
    session = healthy()
    session.mapping[MB_URL] = FakeResponse(403, "forbidden")
    result = check_exit("http://vpn-probe:8888", "uk-01", host_egress_ip="198.51.100.1",
                        cfg=CFG, session=session)
    assert result.status == "blocked"


def test_upstream_429_is_blocked():
    session = healthy()
    session.mapping[DISCOGS_URL] = FakeResponse(429, "slow down")
    result = check_exit("http://vpn-probe:8888", "uk-01", host_egress_ip="198.51.100.1",
                        cfg=CFG, session=session)
    assert result.status == "blocked"


def test_upstream_5xx_is_dead():
    session = healthy()
    session.mapping[MB_URL] = FakeResponse(503, "unavailable")
    result = check_exit("http://vpn-probe:8888", "uk-01", host_egress_ip="198.51.100.1",
                        cfg=CFG, session=session)
    assert result.status == "dead"


def test_upstream_timeout_is_dead():
    session = healthy()
    session.mapping[DISCOGS_URL] = requests.exceptions.ReadTimeout("slow")
    result = check_exit("http://vpn-probe:8888", "uk-01", host_egress_ip="198.51.100.1",
                        cfg=CFG, session=session)
    assert result.status == "dead"


def test_missing_ratelimit_header_is_tolerated():
    session = healthy()
    session.mapping[DISCOGS_URL] = FakeResponse(200, "{}", {})
    result = check_exit("http://vpn-probe:8888", "uk-01", host_egress_ip="198.51.100.1",
                        cfg=CFG, session=session)
    assert result.status == "ok" and result.discogs_remaining is None


def test_detect_host_egress_ip_uses_no_proxy():
    session = FakeSession({TRACE_URL: FakeResponse(200, TRACE_BODY)})
    assert detect_host_egress_ip(CFG, session=session) == "203.0.113.7"
    assert "proxies" not in session.calls[0][1], "host egress must be measured unproxied"


def test_detect_host_egress_ip_returns_none_on_failure():
    session = FakeSession({TRACE_URL: requests.exceptions.ConnectTimeout("nope")})
    assert detect_host_egress_ip(CFG, session=session) is None


def test_unparseable_trace_body_is_dead():
    session = healthy()
    session.mapping[TRACE_URL] = FakeResponse(200, "garbage")
    result = check_exit("http://vpn-probe:8888", "uk-01", host_egress_ip="198.51.100.1",
                        cfg=CFG, session=session)
    assert result.status == "dead"


def test_no_host_egress_ip_disables_the_leak_check():
    result = check_exit("http://vpn-probe:8888", "uk-01", host_egress_ip=None,
                        cfg=CFG, session=healthy())
    assert result.status == "ok"
