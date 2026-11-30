"""The calls konnect answers itself on the U1 tunnel, against a real
HTTP server standing in for Moonraker."""
from __future__ import annotations

import base64
import cgi
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from konnect.relay import RelayCalls


class FakeMoonraker(BaseHTTPRequestHandler):
    uploads: list = []
    refuse = False

    def log_message(self, *_):
        pass

    def do_GET(self):  # noqa: N802
        if self.path == "/server/files/gcodes/.thumbs/a-300x300.png":
            body = b"\x89PNG-bytes"
            self.send_response(200)
        else:
            body = b"nope"
            self.send_response(404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # noqa: N802
        length = self.headers.get("Content-Length")
        form = cgi.FieldStorage(fp=self.rfile, headers=self.headers, environ={
            "REQUEST_METHOD": "POST",
            "CONTENT_TYPE": self.headers["Content-Type"],
            "CONTENT_LENGTH": length})
        type(self).uploads.append({
            "length": length, "root": form.getvalue("root"),
            "path": form.getvalue("path"), "name": form["file"].filename,
            "content": form["file"].file.read()})
        status = 403 if type(self).refuse else 201
        self.send_response(status)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")


@pytest.fixture()
def moonraker():
    FakeMoonraker.uploads, FakeMoonraker.refuse = [], False
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeMoonraker)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def calls(moonraker):
    sent = []
    relay = RelayCalls(moonraker, sent.append, "0.4.0")

    def call(method, params=None, ident=7):
        frame = {"jsonrpc": "2.0", "method": method, "id": ident}
        if params is not None:
            frame["params"] = params
        assert relay.text(json.dumps(frame).encode()) is True
        return json.loads(sent.pop())

    return relay, call, sent


def test_moonrakers_own_calls_are_passed_on(moonraker):
    relay, _, sent = calls(moonraker)
    frame = b'{"jsonrpc":"2.0","method":"printer.info","id":1}'
    assert relay.text(frame) is False
    # A gcode line that merely mentions the name is Moonraker's too.
    script = json.dumps({"jsonrpc": "2.0", "method": "printer.gcode.script",
                         "params": {"script": 'M117 "konnect.info"'}, "id": 2})
    assert relay.text(script.encode()) is False
    assert sent == []


def test_info_says_what_this_relay_can_do(moonraker):
    _, call, _ = calls(moonraker)
    answer = call("konnect.info")
    assert answer["id"] == 7
    assert answer["result"] == {"version": "0.4.0",
                                "features": ["upload", "http.get"]}
    assert "error" in call("konnect.nonsense")


def test_a_thumbnail_is_read_and_nothing_else_is(moonraker):
    _, call, _ = calls(moonraker)
    got = call("konnect.http.get",
               {"path": "/server/files/gcodes/.thumbs/a-300x300.png"})["result"]
    assert got["status"] == 200
    assert base64.b64decode(got["body"]) == b"\x89PNG-bytes"
    assert call("konnect.http.get",
                {"path": "/server/files/gcodes/absent.png"})["result"]["status"] == 404
    for path in ("/printer/emergency_stop", "/server/files/../../machine/reboot",
                 "/access/api_key"):
        assert "error" in call("konnect.http.get", {"path": path})


def test_a_file_arrives_in_parts_and_is_posted_whole(moonraker):
    relay, call, _ = calls(moonraker)
    content = b"G1 X10 Y10 E1\n" * 50000  # 700 kB, several parts
    assert call("konnect.upload.begin", {
        "root": "gcodes", "path": "jobs/cube one.gcode",
        "size": len(content)})["result"] == {}
    for start in range(0, len(content), 256 * 1024):
        relay.binary(content[start:start + 256 * 1024])
    assert call("konnect.upload.end")["result"] == {"size": len(content)}
    (taken,) = FakeMoonraker.uploads
    assert taken["root"] == "gcodes" and taken["path"] == "jobs"
    assert taken["name"] == "cube one.gcode"
    assert taken["content"] == content
    # Moonraker was told the length ahead; nothing was sent as chunks.
    assert taken["length"] is not None and int(taken["length"]) > len(content)


def test_a_short_or_refused_upload_is_an_error(moonraker):
    relay, call, _ = calls(moonraker)
    call("konnect.upload.begin", {"path": "a.gcode", "size": 100})
    relay.binary(b"x" * 40)
    assert "40 of 100" in call("konnect.upload.end")["error"]["message"]

    FakeMoonraker.refuse = True
    call("konnect.upload.begin", {"path": "a.gcode", "size": 3})
    relay.binary(b"abc")
    assert "403" in call("konnect.upload.end")["error"]["message"]

    assert "error" in call("konnect.upload.end")  # nothing in progress
    assert "error" in call("konnect.upload.begin",
                           {"path": "../etc/passwd", "size": 1})
    assert call("konnect.upload.abort")["result"] == {}
