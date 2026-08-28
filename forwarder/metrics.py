"""forwarder/metrics.py - in-process counters rendered as Prometheus text.

The mirror box already runs prometheus-node and zabbix_agent2, so Prometheus
text is the format that fits what is there.

The counter worth watching first is mbf_inflight_high_water: if it stays at 1,
the lane fan-out is decorative and the whole benefit came from the rate setting
against a single IP.
"""

from __future__ import annotations

import threading
from collections import defaultdict
from typing import Dict, Tuple


class Metrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: Dict[Tuple[str, Tuple[Tuple[str, str], ...]], int] = defaultdict(int)
        self._inflight = 0
        self._high_water = 0
        self._wait_max = 0.0

    def incr(self, name: str, **labels: str) -> None:
        key = (name, tuple(sorted(labels.items())))
        with self._lock:
            self._counters[key] += 1

    def enter_flight(self) -> None:
        with self._lock:
            self._inflight += 1
            if self._inflight > self._high_water:
                self._high_water = self._inflight

    def exit_flight(self) -> None:
        with self._lock:
            self._inflight -= 1

    def observe_wait(self, seconds: float) -> None:
        with self._lock:
            if seconds > self._wait_max:
                self._wait_max = seconds

    @property
    def high_water(self) -> int:
        with self._lock:
            return self._high_water

    def render(self) -> str:
        with self._lock:
            counters = dict(self._counters)
            inflight = self._inflight
            high_water = self._high_water
            wait_max = self._wait_max

        lines = []
        seen: set[str] = set()
        for (name, labels), value in sorted(counters.items()):
            metric = f"mbf_{name}"
            if metric not in seen:
                lines.append(f"# TYPE {metric} counter")
                seen.add(metric)
            if labels:
                rendered = ",".join(f'{k}="{v}"' for k, v in labels)
                lines.append(f"{metric}{{{rendered}}} {value}")
            else:
                lines.append(f"{metric} {value}")

        lines.append("# TYPE mbf_inflight gauge")
        lines.append(f"mbf_inflight {inflight}")
        lines.append("# TYPE mbf_inflight_high_water gauge")
        lines.append(f"mbf_inflight_high_water {high_water}")
        lines.append("# TYPE mbf_queue_wait_max_seconds gauge")
        lines.append(f"mbf_queue_wait_max_seconds {wait_max}")
        return "\n".join(lines) + "\n"
