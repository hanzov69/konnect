"""The u1 backend: pairing with the server's Snapmaker U1 driver.

The relay itself is two sockets and a copy loop, and is exercised against
a real server and a real Moonraker (see contrib/u1/README.md). These
cases pin the pairing state machine, which is where a mistake would
either lock a printer out or leave a secret lying around.
"""
from __future__ import annotations

import json
import stat
from unittest import mock

import pytest

from konnect import tunnel
from konnect.tunnel import Rejected, State, U1Tunnel

SERVER = "http://192.168.1.50:8080"


class Answer:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body or {}

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


SYSTEM_INFO = Answer(body={"result": {"system_info": {"product_info": {
    "machine_type": "Snapmaker U1", "serial_number": "8110020000000000test",
    "device_name": "U1-2", "firmware_version": "2.0.0"}}}})
PRINTER_INFO = Answer(body={"result": {"software_version": "2.0.0-paxx12-24"}})


def moonraker(url, **_):
    return SYSTEM_INFO if url.endswith("/machine/system_info") else PRINTER_INFO


def make(tmp_path):
    return U1Tunnel(SERVER, state_path=tmp_path / "state.json")


def test_addresses_follow_the_connector_name(tmp_path):
    t = U1Tunnel("https://pcl.example/", "snapmaker", state_path=tmp_path / "s")
    assert t.base == "https://pcl.example/connectors/snapmaker"
    assert t.tunnel_url == "wss://pcl.example/connectors/snapmaker/ws"
    assert make(tmp_path).tunnel_url == "ws://192.168.1.50:8080/connectors/u1/ws"


def test_registers_with_the_factory_serial_and_keeps_the_claim(tmp_path):
    t = make(tmp_path)
    with mock.patch.object(tunnel.requests, "get", side_effect=moonraker), \
         mock.patch.object(tunnel.requests, "post", return_value=Answer(
             body={"code": "CJ793DTM", "claim": "c" * 64})) as post:
        assert t._pair() == tunnel.POLL_INTERVAL
    assert post.call_args.args[0] == f"{SERVER}/connectors/u1/register"
    assert post.call_args.kwargs["json"] == {
        "serial": "8110020000000000TEST", "model": "U1",
        "firmware": "2.0.0-paxx12-24"}
    status = t.status()
    assert status["phase"] == "waiting_for_approval"
    assert status["code"] == "CJ793DTM"
    assert "claim" not in json.dumps(status)
    # The claim is a secret: the file is this user's alone.
    mode = stat.S_IMODE((tmp_path / "state.json").stat().st_mode)
    assert mode == 0o600
    assert State.load(tmp_path / "state.json").claim == "c" * 64


def test_a_pending_claim_keeps_polling_and_an_approved_one_is_paired(tmp_path):
    t = make(tmp_path)
    t.state = State(server=t.base, code="CJ793DTM", claim="c" * 64)
    with mock.patch.object(tunnel.requests, "get",
                           return_value=Answer(202, {"status": "pending"})):
        assert t._pair() == tunnel.POLL_INTERVAL
    assert t.state.claim
    with mock.patch.object(tunnel.requests, "get", return_value=Answer(
            200, {"status": "approved", "token": "t" * 64})) as get:
        assert t._pair() == 0.0
    assert get.call_args.kwargs["params"] == {"claim": "c" * 64}
    assert t.state.token == "t" * 64
    assert t.state.claim == "" and t.state.code == ""
    assert t.status()["phase"] == "paired"
    assert "t" * 64 not in json.dumps(t.status())


def test_a_rejected_registration_starts_over(tmp_path):
    t = make(tmp_path)
    t.state = State(server=t.base, code="CJ793DTM", claim="c" * 64)
    with mock.patch.object(tunnel.requests, "get", return_value=Answer(404)):
        with pytest.raises(Rejected):
            t._pair()


def test_a_revoked_token_starts_over(tmp_path):
    t = make(tmp_path)
    t.state = State(server=t.base, token="t" * 64)
    refused = tunnel.websocket.WebSocketBadStatusException(
        "Handshake status %d %s", 401, "Unauthorized")
    with mock.patch.object(tunnel.websocket, "create_connection",
                           side_effect=refused):
        with pytest.raises(Rejected):
            t._relay()


def test_a_token_is_not_offered_to_another_server(tmp_path):
    path = tmp_path / "state.json"
    State(server="http://old:8080/connectors/u1", token="t" * 64).save(path)
    assert U1Tunnel(SERVER, state_path=path).state.token == ""
    State(server=f"{SERVER}/connectors/u1", token="t" * 64).save(path)
    assert U1Tunnel(SERVER, state_path=path).state.token == "t" * 64


def test_a_machine_with_no_factory_serial_is_not_registered(tmp_path):
    t = make(tmp_path)
    plain = Answer(body={"result": {"system_info": {}}})
    with mock.patch.object(tunnel.requests, "get", return_value=plain), \
         mock.patch.object(tunnel.requests, "post") as post:
        with pytest.raises(RuntimeError, match="serial_number"):
            t._pair()
    post.assert_not_called()


def test_unpair_forgets_everything(tmp_path):
    t = make(tmp_path)
    t.state = State(server=t.base, token="t" * 64)
    t.state.save(t.state_path)
    t.unpair()
    assert State.load(t.state_path) == State()
    assert t.status()["phase"] == "starting"


def test_a_machine_with_no_server_waits_for_one(tmp_path):
    t = U1Tunnel("", state_path=tmp_path / "state.json")
    assert t.status()["phase"] == "needs_server"
    t.set_server("192.168.1.50", 8080, False)
    assert t.base == f"{SERVER}/connectors/u1"
    assert t.status()["phase"] == "starting"
    # The choice outlives a restart and wins over the one konnect.cfg names.
    again = U1Tunnel("http://pinned:1", state_path=tmp_path / "state.json")
    assert again.server == SERVER


def test_changing_the_server_forgets_the_pairing(tmp_path):
    t = make(tmp_path)
    t.state = State(server=t.base, token="t" * 64)
    t.set_server("other.lan", 8443, True)
    assert t.server == "https://other.lan:8443"
    assert t.state.token == "" and State.load(t.state_path).token == ""
    with pytest.raises(ValueError):
        t.set_server("http://x/y", 8080, False)


def test_the_page_reads_a_settings_file_and_sets_the_server(tmp_path):
    t = U1Tunnel("", state_path=tmp_path / "state.json")
    client = tunnel.create_app(t).test_client()
    ini = "[service::connect]\nhostname = 192.168.1.50\nport = 8080\ntls = 0"
    found = client.post("/settings-file", data=ini, content_type="text/plain")
    assert found.status_code == 200
    assert found.get_json()["hostname"] == "192.168.1.50"
    bad = client.post("/settings-file", data="nope", content_type="text/plain")
    assert bad.status_code == 400 and "error" in bad.get_json()
    set_ = client.post("/server", json={"hostname": "192.168.1.50",
                                        "port": 8080, "tls": False})
    assert set_.status_code == 200 and t.server == SERVER
    assert client.get("/").status_code == 200


def test_an_open_tunnel_clears_the_error_of_an_earlier_attempt(tmp_path):
    """A refused first attempt must not stay on the page beside Connected."""
    import threading

    class Socket:
        def settimeout(self, _):
            pass

        def recv_data(self):
            closed.wait(5)
            return tunnel.websocket.ABNF.OPCODE_CLOSE, b""

        def close(self):
            closed.set()

    closed = threading.Event()
    t = make(tmp_path)
    t.state = State(server=t.base, token="t" * 64)
    t._note("[Errno 111] Connection refused")
    with mock.patch.object(tunnel.websocket, "create_connection",
                           side_effect=lambda *a, **k: Socket()):
        relay = threading.Thread(target=t._relay, daemon=True)
        relay.start()
        for _ in range(200):
            if t.status()["phase"] == "connected":
                break
            closed.wait(0.01)
        status = t.status()
        closed.set()
        relay.join(5)
    assert status["phase"] == "connected" and status["error"] == ""
    assert not relay.is_alive() and t.status()["phase"] == "paired"
