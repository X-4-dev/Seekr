import os

from manager.wgconf import (
    endpoint_of,
    lane_conf_path,
    probe_conf_path,
    render_conf,
    write_conf_atomic,
)

TEMPLATE = """[Interface]
PrivateKey = aVeryPrivateKeyValue=
Address = 172.16.114.33/32
DNS = 10.8.8.8

[Peer]
PublicKey = aVeryPublicKeyValue=
AllowedIPs = 0.0.0.0/0
Endpoint =  grc.vpn-provider.example:51820"""


def test_only_the_endpoint_line_changes():
    out = render_conf(TEMPLATE, "uk-01.vpn-provider.example", chosen_at="2026-08-29T14:31:07Z", score=0.82)
    original = [ln for ln in TEMPLATE.splitlines() if not ln.startswith("Endpoint")]
    produced = [
        ln for ln in out.splitlines()
        if not ln.startswith("Endpoint") and not ln.startswith("#")
    ]
    assert produced == original


def test_key_material_is_byte_identical():
    out = render_conf(TEMPLATE, "uk-01.vpn-provider.example", chosen_at="2026-08-29T14:31:07Z", score=0.82)
    assert "PrivateKey = aVeryPrivateKeyValue=" in out
    assert "PublicKey = aVeryPublicKeyValue=" in out
    assert "Address = 172.16.114.33/32" in out
    assert "DNS = 10.8.8.8" in out


def test_endpoint_is_rewritten_with_hostname_not_ip():
    out = render_conf(TEMPLATE, "uk-01.vpn-provider.example", chosen_at="2026-08-29T14:31:07Z", score=0.82)
    assert "Endpoint = uk-01.vpn-provider.example:51820" in out
    assert "grc.vpn-provider.example" not in out


def test_provenance_comment_is_prepended():
    out = render_conf(TEMPLATE, "uk-01.vpn-provider.example", chosen_at="2026-08-29T14:31:07Z", score=0.82)
    first = out.splitlines()[0]
    assert first.startswith("# managed by rotator-manager")
    assert "2026-08-29T14:31:07Z" in first
    assert "0.82" in first


def test_render_is_idempotent_over_its_own_output():
    once = render_conf(TEMPLATE, "uk-01.vpn-provider.example", chosen_at="2026-08-29T14:31:07Z", score=0.82)
    twice = render_conf(once, "uk-01.vpn-provider.example", chosen_at="2026-08-29T14:31:07Z", score=0.82)
    assert once == twice


def test_template_without_endpoint_is_rejected():
    try:
        render_conf("[Interface]\nPrivateKey = x=\n", "uk-01.vpn-provider.example",
                    chosen_at="2026-08-29T14:31:07Z", score=0.1)
    except ValueError as exc:
        assert "Endpoint" in str(exc)
    else:
        raise AssertionError("expected ValueError for a template with no Endpoint line")


def test_endpoint_of_reads_back_the_host():
    out = render_conf(TEMPLATE, "uk-01.vpn-provider.example", chosen_at="2026-08-29T14:31:07Z", score=0.82)
    assert endpoint_of(out) == "uk-01.vpn-provider.example"
    assert endpoint_of("no endpoint here") is None


def test_write_is_atomic_and_leaves_no_tmp(tmp_path):
    target = tmp_path / "wg3.conf"
    write_conf_atomic(str(target), "hello\n")
    assert target.read_text() == "hello\n"
    write_conf_atomic(str(target), "replaced\n")
    assert target.read_text() == "replaced\n"
    assert [p.name for p in tmp_path.iterdir()] == ["wg3.conf"]


def test_path_helpers():
    assert lane_conf_path("/wireguard", 3) == os.path.join("/wireguard", "wg3.conf")
    assert probe_conf_path("/wireguard") == os.path.join("/wireguard", "wg-probe.conf")
