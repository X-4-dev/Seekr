"""Structural checks on the deployed stack definition.

These guard wiring mistakes that unit tests cannot see and that fail silently
in production -- most importantly a lane that comes up with no tunnel at all.
"""
import io
import os

import pytest
import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
LANES = [f"vpn{i}" for i in range(1, 15)]


@pytest.fixture(scope="module")
def compose():
    with io.open(os.path.join(ROOT, "docker-compose.yaml"), encoding="utf-8") as fh:
        return yaml.safe_load(fh.read())


@pytest.fixture(scope="module")
def services(compose):
    return compose["services"]


@pytest.fixture(scope="module")
def haproxy_cfg():
    with io.open(os.path.join(ROOT, "haproxy.cfg"), encoding="utf-8") as fh:
        return fh.read()


# ---- the silent-leak guard ------------------------------------------------


@pytest.mark.parametrize("name", LANES + ["vpn-probe"])
def test_every_tunnelled_service_declares_its_wg_conf(services, name):
    """The entrypoint defaults to /etc/wireguard/wg0.conf.

    When that file is absent it does NOT fail -- it falls back to running
    tinyproxy with direct egress. The lane then proxies via the host with no
    tunnel at all, and the `nc -z 1.1.1.1 443` healthcheck still reports it
    healthy. Measured on 2026-08-29: all 14 lanes were silently egressing as
    the host because the conf was mounted at wgN.conf, not wg0.conf.
    """
    env = services[name].get("environment") or {}
    assert env.get("WG_CONF"), f"{name} must set WG_CONF or it will not tunnel"


@pytest.mark.parametrize("name", LANES + ["vpn-probe"])
def test_wg_conf_matches_the_mounted_file(services, name):
    env = services[name].get("environment") or {}
    declared = env["WG_CONF"]
    mounted = [v.split(":")[1] for v in services[name]["volumes"] if "/etc/wireguard/" in v]
    assert declared in mounted, f"{name} declares {declared} but mounts {mounted}"


def test_host_exit_has_no_wg_conf(services):
    """host-exit is the 15th, deliberately un-tunnelled exit."""
    env = services["host-exit"].get("environment") or {}
    assert env.get("WG_CONF") is None
    assert not any("/etc/wireguard/" in v for v in services["host-exit"]["volumes"])


# ---- the probe must never serve production traffic ------------------------


def test_probe_is_not_in_the_haproxy_backend(haproxy_cfg):
    assert "vpn-probe" not in haproxy_cfg and "vpn_probe" not in haproxy_cfg


def test_haproxy_has_exactly_the_fourteen_lanes(haproxy_cfg):
    assert haproxy_cfg.count("server vpn") == 14


# ---- boot ordering --------------------------------------------------------


def test_haproxy_does_not_gate_startup_on_lane_health(services):
    """One flaky endpoint must not stop HAProxy starting at all."""
    conds = {v["condition"] for v in services["haproxy"]["depends_on"].values()}
    assert conds == {"service_started"}


@pytest.mark.parametrize("name", LANES + ["vpn-probe"])
def test_lane_waits_for_the_conf_to_exist(services, name):
    """Compose binds wgN.conf as a FILE; if missing, Docker makes a DIRECTORY."""
    dep = services[name].get("depends_on", {}).get("rotator-init", {})
    assert dep.get("condition") == "service_completed_successfully"


# ---- the admin socket -----------------------------------------------------


def test_admin_socket_is_on_a_path_haproxy_can_write(services, compose, haproxy_cfg):
    """haproxy runs as uid 99; a volume at a path absent from the image is
    root-owned and HAProxy exits with 'cannot bind UNIX socket'."""
    assert "stats socket /var/lib/haproxy/admin.sock" in haproxy_cfg
    assert "rotator-run:/var/lib/haproxy" in services["haproxy"]["volumes"]
    assert "rotator-run:/var/lib/haproxy" in services["rotator-manager"]["volumes"]
    assert "rotator-run" in (compose.get("volumes") or {})
    for svc in services.values():
        for vol in svc.get("volumes") or []:
            assert "/var/run/haproxy" not in vol, "old root-owned socket path still mounted"


# ---- manager wiring -------------------------------------------------------


def test_manager_mounts(services):
    vols = services["rotator-manager"]["volumes"]
    assert "/var/run/docker.sock:/var/run/docker.sock" in vols
    assert "./vpn-confs:/vpn-confs:ro" in vols
    assert "./wireguard:/wireguard" in vols


def test_ports_default_to_the_tailnet_address(services):
    assert services["haproxy"]["ports"] == ["${ROTATOR_BIND_IP:-100.64.10.14}:3128:3128"]
    assert services["rotator-manager"]["ports"] == ["${ROTATOR_BIND_IP:-100.64.10.14}:9101:9101"]


def test_init_is_a_one_shot_bootstrap(services):
    assert services["rotator-init"]["command"] == ["--bootstrap"]
    assert services["rotator-init"]["restart"] == "no"


def test_each_lane_mounts_its_own_conf(services):
    for i, name in enumerate(LANES, start=1):
        assert f"./wireguard/wg{i}.conf:/etc/wireguard/wg{i}.conf:ro" in services[name]["volumes"]


def test_manager_pins_its_log_retention(services):
    """An unpinned window is the failure this whole record guards against.

    Per-probe logging is only useful if it is still there days later. Without
    explicit options the retention is the daemon's default, which is not
    something this stack controls -- and the loss is silent, discovered only
    when someone goes looking for a window that has already rolled.
    """
    logging_cfg = services["rotator-manager"].get("logging")
    assert logging_cfg, "rotator-manager must pin its logging options"
    options = logging_cfg.get("options") or {}
    assert options.get("max-size") and options.get("max-file"), \
        f"both max-size and max-file are needed to bound retention: {options}"


MANAGER_IMAGE = "registry.example/ip-rotator-manager:latest"


@pytest.mark.parametrize("name", ["rotator-manager", "rotator-init"])
def test_the_manager_is_pulled_not_built(services, name):
    """The deployment host does not build images.

    A `build:` key here silently changes where the code comes from: compose
    would build from the local checkout instead of pulling the artefact the
    build server produced, so the host could run something that was never
    pushed. Nothing about the running stack would look wrong.
    """
    svc = services[name]
    assert svc.get("image") == MANAGER_IMAGE, f"{name} must run the published image"
    assert "build" not in svc, (
        f"{name} must not carry a build: key -- the deployment host pulls. "
        "Rebuild and push with ./build_manager.sh instead."
    )


def test_init_and_manager_share_one_image(services):
    """rotator-init is the same code run with --bootstrap.

    If they were ever pinned to different images, bootstrap could write lane
    confs with one version's template logic while the manager read them with
    another's.
    """
    assert services["rotator-init"]["image"] == services["rotator-manager"]["image"]
    assert services["rotator-init"]["command"] == ["--bootstrap"]
