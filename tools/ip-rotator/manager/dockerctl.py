"""Container control via the docker SDK.

The client is injectable so tests never need a running daemon, and the clock is
injectable so timeout behaviour is deterministic rather than wall-clock bound.
"""
from __future__ import annotations

import time


class DockerControl:
    def __init__(self, client=None, sleep=time.sleep, clock=time.monotonic):
        if client is None:
            import docker  # imported lazily so tests need no daemon

            client = docker.from_env()
        self.client = client
        self._sleep = sleep
        self._clock = clock

    @staticmethod
    def lane_container(cfg, lane: int) -> str:
        return f"{cfg.lane_container_prefix}{lane}"

    def restart(self, name: str, timeout: int = 10) -> None:
        self.client.containers.get(name).restart(timeout=timeout)

    def wait_running(self, name: str, timeout: float, poll: float = 1.0) -> bool:
        deadline = self._clock() + timeout
        container = self.client.containers.get(name)
        while True:
            container.reload()
            if container.status == "running":
                return True
            if self._clock() >= deadline:
                return False
            self._sleep(poll)
