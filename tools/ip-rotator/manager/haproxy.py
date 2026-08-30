"""Client for HAProxy's admin stats socket.

The socket is a line protocol: send one command terminated by a newline, read
until the peer closes the connection. `show stat` answers with CSV whose first
line is a '#'-prefixed header.

The transport is injectable. Everything that matters here -- CSV parsing,
status extraction, command formatting -- is pure logic, and AF_UNIX does not
exist on Windows; separating them keeps that logic under test on every
platform rather than only in the container.
"""
from __future__ import annotations

import socket

VALID_STATES = ("ready", "drain", "maint")


def unix_transport(socket_path: str, timeout: float):
    """Build a transport that speaks one command over a unix socket."""

    def send(cmd: str) -> str:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(socket_path)
            sock.sendall(f"{cmd}\n".encode())
            chunks = []
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        return b"".join(chunks).decode(errors="replace")

    return send


class HaproxyAdmin:
    def __init__(self, socket_path: str | None = None, backend: str = "web_backend",
                 timeout: float = 5.0, transport=None):
        self.socket_path = socket_path
        self.backend = backend
        self.timeout = timeout
        self._transport = transport

    def command(self, cmd: str) -> str:
        transport = self._transport
        if transport is None:
            transport = unix_transport(self.socket_path, self.timeout)
        return transport(cmd)

    def show_stat(self) -> dict[str, dict[str, str]]:
        raw = self.command("show stat")
        lines = [ln for ln in raw.splitlines() if ln.strip()]
        if not lines:
            return {}
        header = [h.strip() for h in lines[0].lstrip("# ").split(",")]
        rows: dict[str, dict[str, str]] = {}
        for line in lines[1:]:
            fields = line.split(",")
            row = dict(zip(header, fields))
            name = row.get("svname")
            if name:
                rows[name] = row
        return rows

    def server_status(self, server: str) -> str:
        row = self.show_stat().get(server)
        if row is None:
            return "UNKNOWN"
        # HAProxy reports transitional states like "DOWN 1/3"; take the word.
        return (row.get("status") or "UNKNOWN").split()[0] if row.get("status") else "UNKNOWN"

    def server_sessions(self, server: str) -> int:
        row = self.show_stat().get(server)
        if row is None:
            return 0
        try:
            return int(row.get("scur") or 0)
        except ValueError:
            return 0

    def set_server_state(self, server: str, state: str) -> None:
        if state not in VALID_STATES:
            raise ValueError(f"invalid server state {state!r}; expected one of {VALID_STATES}")
        self.command(f"set server {self.backend}/{server} state {state}")
