import pytest

from manager.config import load_config
from manager.dockerctl import DockerControl

CFG = load_config(None, env={})


class FakeContainer:
    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.restarts = 0

    @property
    def status(self):
        return self.statuses[0]

    def reload(self):
        if len(self.statuses) > 1:
            self.statuses.pop(0)

    def restart(self, timeout=10):
        self.restarts += 1


class FakeContainers:
    def __init__(self, mapping):
        self.mapping = mapping

    def get(self, name):
        if name not in self.mapping:
            raise KeyError(name)
        return self.mapping[name]


class FakeClient:
    def __init__(self, mapping):
        self.containers = FakeContainers(mapping)


class FakeClock:
    """Advances only when sleep() is called, so timeouts are deterministic."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def test_lane_container_name():
    assert DockerControl.lane_container(CFG, 3) == "ip_rotator-vpn3"


def test_restart_calls_through():
    container = FakeContainer(["running"])
    ctl = DockerControl(client=FakeClient({"ip_rotator-vpn3": container}))
    ctl.restart("ip_rotator-vpn3")
    assert container.restarts == 1


def test_wait_running_returns_true_once_running():
    container = FakeContainer(["restarting", "restarting", "running"])
    clock = FakeClock()
    ctl = DockerControl(client=FakeClient({"a": container}), sleep=clock.sleep, clock=clock)
    assert ctl.wait_running("a", timeout=10, poll=1.0) is True


def test_wait_running_times_out():
    container = FakeContainer(["restarting"])
    clock = FakeClock()
    ctl = DockerControl(client=FakeClient({"a": container}), sleep=clock.sleep, clock=clock)
    assert ctl.wait_running("a", timeout=3, poll=1.0) is False
    assert clock.now >= 3, "should have consumed the whole budget before giving up"


def test_wait_running_true_immediately_does_not_sleep():
    clock = FakeClock()
    ctl = DockerControl(client=FakeClient({"a": FakeContainer(["running"])}),
                        sleep=clock.sleep, clock=clock)
    assert ctl.wait_running("a", timeout=10, poll=1.0) is True
    assert clock.now == 0.0


def test_missing_container_raises():
    ctl = DockerControl(client=FakeClient({}))
    with pytest.raises(KeyError):
        ctl.restart("nope")
