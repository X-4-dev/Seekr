import os
import socket
import threading

import pytest

from manager.haproxy import HaproxyAdmin

STAT_CSV = (
    "# pxname,svname,scur,status,\n"
    "web_backend,vpn1,3,UP,\n"
    "web_backend,vpn2,0,DOWN,\n"
    "web_backend,vpn3,1,DRAIN,\n"
    "web_backend,vpn4,0,DOWN 1/3,\n"
    "web_backend,BACKEND,4,UP,\n"
)


class FakeTransport:
    """Records commands and replies the way the stats socket would."""

    def __init__(self, reply=STAT_CSV):
        self.sent: list[str] = []
        self.reply = reply

    def __call__(self, cmd: str) -> str:
        self.sent.append(cmd)
        return self.reply if cmd.startswith("show stat") else "\n"


def admin(transport=None, backend="web_backend"):
    return HaproxyAdmin(backend=backend, transport=transport or FakeTransport())


# ---- parsing and command formatting: run on every platform ----------------


def test_show_stat_parses_servers():
    stats = admin().show_stat()
    assert stats["vpn1"]["status"] == "UP"
    assert stats["vpn2"]["status"] == "DOWN"
    assert stats["BACKEND"]["scur"] == "4"


def test_server_status_and_sessions():
    a = admin()
    assert a.server_status("vpn3") == "DRAIN"
    assert a.server_sessions("vpn1") == 3
    assert a.server_sessions("vpn2") == 0


def test_transitional_status_is_reduced_to_the_word():
    assert admin().server_status("vpn4") == "DOWN"


def test_unknown_server_status_is_reported_not_raised():
    a = admin()
    assert a.server_status("vpn99") == "UNKNOWN"
    assert a.server_sessions("vpn99") == 0


def test_empty_reply_is_tolerated():
    a = admin(FakeTransport(reply=""))
    assert a.show_stat() == {}
    assert a.server_status("vpn1") == "UNKNOWN"


def test_unparseable_session_count_is_zero():
    csv = "# pxname,svname,scur,status,\nweb_backend,vpn1,notanumber,UP,\n"
    assert admin(FakeTransport(reply=csv)).server_sessions("vpn1") == 0


def test_set_server_state_sends_the_backend_qualified_command():
    transport = FakeTransport()
    admin(transport).set_server_state("vpn4", "drain")
    assert transport.sent[-1] == "set server web_backend/vpn4 state drain"


def test_set_server_state_accepts_ready_drain_maint():
    transport = FakeTransport()
    a = admin(transport)
    for state in ("ready", "drain", "maint"):
        a.set_server_state("vpn1", state)
    assert [c.split()[-1] for c in transport.sent] == ["ready", "drain", "maint"]


def test_set_server_state_rejects_a_bogus_state():
    transport = FakeTransport()
    with pytest.raises(ValueError):
        admin(transport).set_server_state("vpn4", "banana")
    assert transport.sent == [], "a rejected state must not reach the socket"


# ---- the real unix socket: Linux only -------------------------------------


@pytest.fixture
def fake_socket(tmp_path):
    """A real HAProxy-shaped stats socket. Skips where AF_UNIX does not exist."""
    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("AF_UNIX unavailable on this platform (Windows)")

    path = str(tmp_path / "admin.sock")
    received: list[str] = []
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen(8)

    def serve():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            with conn:
                data = conn.recv(4096).decode()
                received.append(data.strip())
                conn.sendall(STAT_CSV.encode() if data.startswith("show stat") else b"\n")

    threading.Thread(target=serve, daemon=True).start()
    yield path, received
    server.close()
    if os.path.exists(path):
        os.unlink(path)


def test_real_unix_socket_roundtrip(fake_socket):
    path, received = fake_socket
    a = HaproxyAdmin(path)
    assert a.server_status("vpn1") == "UP"
    a.set_server_state("vpn4", "drain")
    assert received[-1] == "set server web_backend/vpn4 state drain"
