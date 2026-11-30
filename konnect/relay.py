"""The calls konnect answers itself on the U1 tunnel.

Everything the server's driver sends down the tunnel is Moonraker's
JSON-RPC and is passed on untouched, with two exceptions. Moonraker's
websocket cannot carry a file, in either direction: an upload is an HTTP
form, and a thumbnail is an HTTP download. The server cannot reach this
machine's HTTP, so for those two the driver calls konnect instead, under
method names Moonraker does not have:

    konnect.info           -> {"version", "features"}
    konnect.http.get       {"path"}  -> {"status", "body" (base64)}
    konnect.upload.begin   {"root", "path", "size"}
        ... the file, as binary frames ...
    konnect.upload.end     -> {"size"}   once Moonraker has taken the form
    konnect.upload.abort

Moonraker neither sends nor reads a binary frame, so a binary frame from
the server is always a part of the file being uploaded.
"""
from __future__ import annotations

import base64
import json
import logging
import posixpath
import queue
import uuid
from threading import Thread
from typing import Any, Callable

import requests

log = logging.getLogger(__name__)

FEATURES = ["upload", "http.get"]
# The only thing konnect.http.get reads: files under Moonraker's roots.
GET_PREFIX = "/server/files/"
GET_LIMIT = 2 * 1024 * 1024
# How many parts of a file may wait for Moonraker. A full queue holds the
# tunnel's reader, which is what slows the server down to Moonraker's pace.
QUEUE_PARTS = 8
HTTP_TIMEOUT = 30.0


class _Body:
    """A file-like body of a known length, fed from the tunnel.

    requests sends a body with a length as it is, and one without as
    chunks; Moonraker is given the length.
    """

    def __init__(self, head: bytes, size: int, tail: bytes, parts: "queue.Queue"):
        self.len = len(head) + size + len(tail)
        self._pending = [head]
        self._left = size
        self._tail = tail
        self._parts = parts

    def read(self, amount: int = -1) -> bytes:
        while not self._pending:
            if self._left <= 0:
                if self._tail is None:
                    return b""
                self._pending.append(self._tail)
                self._tail = None
                break
            part = self._parts.get()
            if part is None:
                raise IOError("the upload was abandoned")
            part = part[:self._left]
            self._left -= len(part)
            self._pending.append(part)
        chunk = self._pending[0]
        if amount is None or amount < 0 or amount >= len(chunk):
            self._pending.pop(0)
            return chunk
        self._pending[0] = chunk[amount:]
        return chunk[:amount]


class _Upload:
    """One file on its way to Moonraker's upload form."""

    def __init__(self, moonraker_http: str, root: str, path: str, size: int):
        self.size = size
        self.received = 0
        self.parts: "queue.Queue" = queue.Queue(maxsize=QUEUE_PARTS)
        self.error = ""
        boundary = uuid.uuid4().hex
        folder, name = posixpath.split(path)
        fields = [("root", root)] + ([("path", folder)] if folder else [])
        head = "".join(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"'
            f"\r\n\r\n{value}\r\n" for key, value in fields)
        head += (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
                 f'filename="{_quoted(name)}"\r\n'
                 "Content-Type: application/octet-stream\r\n\r\n")
        body = _Body(head.encode("utf-8"), size,
                     f"\r\n--{boundary}--\r\n".encode(), self.parts)
        self._thread = Thread(
            target=self._post, name="konnect-u1-upload", daemon=True,
            args=(f"{moonraker_http}/server/files/upload", boundary, body))
        self._thread.start()

    def _post(self, url: str, boundary: str, body: _Body) -> None:
        try:
            answer = requests.post(
                url, data=body, timeout=HTTP_TIMEOUT,
                headers={"Content-Type":
                         f"multipart/form-data; boundary={boundary}"})
            if answer.status_code >= 400:
                self.error = f"HTTP {answer.status_code} {answer.text[:200].strip()}"
        except Exception as exc:  # noqa: BLE001 - reported to the server
            self.error = str(exc)
        finally:
            # Whatever is still queued has nowhere to go.
            self._drain()

    def _drain(self) -> None:
        while True:
            try:
                self.parts.get_nowait()
            except queue.Empty:
                return

    def feed(self, part: bytes) -> None:
        self.received += len(part)
        while self._thread.is_alive():
            try:
                self.parts.put(part, timeout=0.5)
                return
            except queue.Full:
                continue

    def finish(self) -> str:
        """Wait for Moonraker. Returns what went wrong, or ''."""
        if self.received != self.size:
            self.abandon()
            return (f"{self.received} of {self.size} bytes arrived")
        self._thread.join(HTTP_TIMEOUT + 5)
        if self._thread.is_alive():
            return "Moonraker did not finish taking the file"
        return self.error

    def abandon(self) -> None:
        if self._thread.is_alive():
            try:
                self.parts.put(None, timeout=1.0)
            except queue.Full:
                pass


def _quoted(name: str) -> str:
    return name.replace("\\", "\\\\").replace('"', '\\"')


class RelayCalls:
    """Answers the konnect.* calls. ``reply`` sends one text frame up."""

    def __init__(self, moonraker_http: str, reply: Callable[[str], None],
                 version: str = ""):
        self.moonraker_http = moonraker_http.rstrip("/")
        self.reply = reply
        self.version = version
        self.upload: _Upload | None = None

    def text(self, data: bytes) -> bool:
        """Take one text frame from the server. True if it was ours."""
        if b'"konnect.' not in data:
            return False
        try:
            call = json.loads(data)
        except ValueError:
            return False
        method = call.get("method") if isinstance(call, dict) else None
        if not isinstance(method, str) or not method.startswith("konnect."):
            return False
        frame: dict[str, Any] = {"jsonrpc": "2.0", "id": call.get("id")}
        try:
            frame["result"] = self._answer(method, call.get("params") or {})
        except Exception as exc:  # noqa: BLE001 - becomes the call's error
            frame["error"] = {"code": 400, "message": str(exc)}
        if call.get("id") is not None:
            self.reply(json.dumps(frame))
        return True

    def binary(self, data: bytes) -> None:
        """Take one part of the file being uploaded."""
        if self.upload is not None:
            self.upload.feed(data)

    def close(self) -> None:
        if self.upload is not None:
            self.upload.abandon()
            self.upload = None

    def _answer(self, method: str, params: dict) -> Any:
        if method == "konnect.info":
            return {"version": self.version, "features": FEATURES}
        if method == "konnect.http.get":
            return self._get(str(params.get("path") or ""))
        if method == "konnect.upload.begin":
            self.close()
            path = str(params.get("path") or "").strip("/")
            size = int(params.get("size"))
            if not path or ".." in path.split("/") or size < 0:
                raise ValueError("that is not a file to upload")
            self.upload = _Upload(self.moonraker_http,
                                  str(params.get("root") or "gcodes"),
                                  path, size)
            return {}
        if method == "konnect.upload.end":
            if self.upload is None:
                raise ValueError("no upload is in progress")
            taken, self.upload = self.upload, None
            if error := taken.finish():
                raise RuntimeError(error)
            return {"size": taken.size}
        if method == "konnect.upload.abort":
            self.close()
            return {}
        raise ValueError("Method not found")

    def _get(self, path: str) -> dict:
        if not path.startswith(GET_PREFIX) or ".." in path.split("/"):
            raise ValueError("konnect.http.get reads files under "
                             f"{GET_PREFIX} only")
        answer = requests.get(self.moonraker_http + path, timeout=HTTP_TIMEOUT,
                              stream=True)
        try:
            body = answer.raw.read(GET_LIMIT + 1, decode_content=True)
        finally:
            answer.close()
        if len(body) > GET_LIMIT:
            raise ValueError("that file is too large to read this way")
        return {"status": answer.status_code,
                "body": base64.b64encode(body).decode("ascii")}
